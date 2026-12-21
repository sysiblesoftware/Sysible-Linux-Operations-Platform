"""Sysible Baseline — desired-state configuration for the fleet (FastAPI service).

WHERE THIS SITS. Baseline declares what a host's configuration must be; Salt
makes it so; the event rules decide what happens afterwards. It does not talk to
hosts, and that is deliberate — the Controller already holds the only
authenticated channel to every enrolled agent, and giving a second service its
own fleet credentials doubles the blast radius of a compromise for no gain.

So the flow mirrors Sysible Flashback's, in the other direction:

    Controller  --GET  /api/agent/desired?host_id=--> Baseline   (what should it be?)
    Controller  --runs salt-call on the host via its own agent channel-->
    Controller  --POST /api/agent/result----------->  Baseline   (here is what happened)

Baseline parses that result, decides which rules fired, and records both. The
Controller carries out the actions, because the Controller is the thing with a
channel to the host.

Both agent routes are guarded by one bearer token and FAIL CLOSED without it:
they describe and record a fleet's configuration, which is not public.
"""

from __future__ import annotations


import logging

from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from . import applog, build, controller, eda, env, identity, salt, store, ui

# THE RING GOES UP AT IMPORT, not at startup: uvicorn logs its own startup, and
# a ring attached afterwards would miss the one stretch of log an operator most
# wants after a service refuses to come up.
applog.install("sysible.baseline")
_log = logging.getLogger("sysible.baseline")

app = FastAPI(title="Sysible Baseline", docs_url=None, redoc_url=None, openapi_url=None)

_MAX_REQUEST_BYTES = int(env.getenv("MAX_REQUEST_BYTES", str(16 * 1024 * 1024)))


@app.middleware("http")
async def _cap_body(request: Request, call_next):
    """A state is text and a salt return is a JSON document; neither is large.
    An uncapped body on an authenticated endpoint is a memory exhaustion away
    from taking the service down."""
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > _MAX_REQUEST_BYTES:
        return JSONResponse({"detail": "Request body too large."}, status_code=413)
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    return resp


@app.on_event("startup")
def _startup() -> None:
    store.init_db()
    notice = identity.startup_notice()
    print(notice, flush=True)
    # ...and into the ring, so the Logs view opens on how this service started
    # rather than on whatever happened to be logged first.
    _log.info("Baseline started \u2014 %s", " ".join(str(notice).split()))
    reason = controller.unavailable_reason()
    _log.info("Controller link: %s", reason or "configured")


# --------------------------------------------------------------------------- #
# Identity
# --------------------------------------------------------------------------- #
def _require(request: Request, role: str = "operator"):
    who = identity.current(request)
    if who is None:
        raise HTTPException(status_code=401, detail=identity.deny_reason(request)[1])
    if role == "operator" and who.role not in ("operator", "superuser"):
        raise HTTPException(status_code=403, detail="This needs an operator account.")
    if role == "superuser" and who.role != "superuser":
        raise HTTPException(status_code=403, detail="This needs a superuser account.")
    return who


def _require_read(request: Request):
    """Signed in, any role.

    The console is served to anyone the gateway authenticates and renders
    read-only for a role that cannot write (CAN_WRITE in ui.py). But every READ
    endpoint it then calls demanded an operator, so an auditor got a console
    where each panel in turn said "This needs an operator account" — a
    read-only mode that could not read. Reading the declaration and what
    happened when it was applied is what an auditor is for.

    Writing is unchanged: every route that stores, assigns, or applies anything
    still goes through _require(..., "operator").
    """
    who = identity.current(request)
    if who is None:
        raise HTTPException(status_code=401, detail=identity.deny_reason(request)[1])
    return who


def _require_agent(request: Request) -> None:
    if not identity.agent_auth_ok(request):
        raise HTTPException(
            status_code=503 if not identity.agent_configured() else 401,
            detail=("Baseline has no agent token configured, so it cannot describe or "
                    "record configuration. Set SYSIBLE_BASELINE_AGENT_TOKEN on this "
                    "service and on the Controller.")
            if not identity.agent_configured() else "Bad agent token.")


# --------------------------------------------------------------------------- #
# Console (humans)
# --------------------------------------------------------------------------- #
@app.get("/", response_class=HTMLResponse)
def console(request: Request):
    who = identity.current(request)
    if who is None:
        code, why = identity.deny_reason(request)
        return HTMLResponse(ui.refusal_page(code, why), status_code=401)
    return HTMLResponse(ui.console_page(who))


@app.get("/favicon.svg")
def favicon():
    return PlainTextResponse(ui.FAVICON_SVG, media_type="image/svg+xml",
                             headers={"Cache-Control": "public, max-age=86400"})


@app.get("/api/health")
def health() -> dict:
    return {"status": "ok", "service": "baseline"}


@app.get("/api/whoami")
def whoami(request: Request) -> dict:
    """Who the gateway says this is, and how this service is trusting it.

    Flashback and the Visualizer both have this route; Baseline did not, which is
    why the posture below had nowhere to go.

    `shared_secret_fallback` is the part worth having. Baseline authenticates the
    gateway with SYSIBLE_BASELINE_GATEWAY_SECRET, held only by the gateway and
    this service, so that a flaw in some OTHER service is not one hop from a
    forged Baseline superuser -- and a Baseline superuser can declare a state
    that runs as root on the whole fleet. With that variable unset we fall back
    to SYSIBLE_SSO_SHARED_SECRET, which every service on the network holds, and
    the hop exists again.

    That fallback is deliberate (an upgrade must not brick the console) and it is
    announced at startup. ON STDOUT, which nobody reads. The blast radius here is
    larger than the updater's -- the fleet rather than one host -- so the console
    gets to show it.

    AUTHENTICATED, deliberately. /api/health is public, and "this deployment
    shares the platform-wide secret" is precisely the sentence an attacker would
    like to read before trying it.
    """
    who = _require_read(request)
    return {
        "user": who.user,
        "role": who.role,
        "can_write": who.can_write,
        "gateway_configured": identity.gateway_configured(),
        "shared_secret_fallback": identity.shared_secret_fallback(),
    }


@app.get("/api/states")
def api_states(request: Request) -> dict:
    _require_read(request)
    return {"states": store.list_states()}


@app.get("/api/kinds")
def api_kinds(request: Request) -> dict:
    """What a state can be made of, for the console to draw its forms from.

    Served rather than duplicated in JavaScript so the fields the browser shows
    and the fields the generator reads cannot drift apart.
    """
    _require_read(request)
    return {"kinds": build.catalog()}


@app.get("/api/templates")
def api_templates(request: Request) -> dict:
    """Somewhere to start, instead of a blank builder.

    Generated through the real emitters (see build.templates), so a starting
    point cannot show a shape the builder would not actually produce. Offered
    only — nothing here touches a host until it is saved and assigned.
    """
    _require_read(request)
    return {"templates": build.templates()}


@app.get("/api/states/{name}")
def api_state(name: str, request: Request, version: int = Query(default=0)) -> dict:
    _require_read(request)
    # Asking for a version used to walk the version list and then return
    # latest_state() regardless, so "what did this say before" answered with
    # what it says now — on a screen whose whole purpose is comparing them.
    rec = store.get_state(name, version) if version else store.latest_state(name)
    if rec is None:
        raise HTTPException(status_code=404, detail="No such state.")
    return {"state": rec, "versions": store.state_versions(name)}


def _sls_from(body: dict, name: str):
    """(sls, source, items) for a save or a preview.

    `items` means the builder; `sls` means someone typed YAML. Sent both, the
    builder wins — it is the editor that was open, and the SLS beside it is the
    preview it generated.
    """
    body = body or {}
    if body.get("items") is not None:
        items = build.normalise(body.get("items"))
        wrong = build.problems(items)
        if wrong:
            raise HTTPException(status_code=400, detail=" ".join(wrong))
        return build.to_sls(items), "builder", items
    return str(body.get("sls") or ""), "yaml", []


@app.post("/api/states/{name}/preview")
def api_preview_state(name: str, request: Request, body: dict = Body(...)) -> dict:
    """The SLS these items would produce, without saving anything.

    The console's YAML view calls this instead of generating the text itself:
    the preview an operator reads has to be the same string the fleet runs, and
    it is this module that writes that string.
    """
    _require(request, "operator")
    sls, source, items = _sls_from(body, name)
    return {"sls": sls, "source": source, "items": items}


@app.post("/api/states/{name}")
def api_save_state(name: str, request: Request, body: dict = Body(...)) -> dict:
    who = _require(request, "operator")
    sls, source, items = _sls_from(body, name)
    try:
        # Reject here rather than at apply time: a state that cannot build a
        # command is a state that would fail on every host it is assigned to.
        salt.apply_command(sls, state_name=name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return store.save_state(name, sls, author=who.user, source=source, items=items)


@app.get("/api/targets")
def api_targets(request: Request) -> dict:
    """The fleet, for the assign box.

    Typing a host id from memory is how a state gets assigned to a host that
    does not exist — and nothing says so, because an assignment to an unknown
    target is indistinguishable from one whose host has not checked in yet.
    """
    who = _require_read(request)
    hosts, envs, note = controller.list_targets(who)
    # THE LEFTOVERS, named here because nothing else can see them. Every screen
    # in the console draws its hosts from this list, so a target with
    # assignments and no host renders NOWHERE -- while /api/agent/desired still
    # answers it by host_id. The host is gone from every screen and still
    # configured.
    #
    # `fleet_known` is what stops that becoming nonsense during an outage: every
    # failure path above returns an EMPTY host list, so without it every
    # assignment in the fleet would be reported as a leftover and the console
    # would offer to clear the lot. With no Controller configured there is no
    # fleet to be absent from, so nothing is a leftover either.
    fleet_known = controller.configured() and note is None
    orphans = []
    if fleet_known:
        live = {h["id"] for h in hosts}
        orphans = [t for t in store.assigned_targets()
                   if not t.startswith("env:") and t not in live]
    return {"hosts": hosts, "environments": envs, "note": note,
            "fleet_known": fleet_known, "orphans": orphans}


@app.delete("/api/states/{name}")
def api_delete_state(name: str, request: Request) -> dict:
    """Delete a state, its versions, and its assignments.

    There was no way to do this at all: rules had a delete and states did not,
    so a state created by mistake stayed on the screen for good.
    """
    _require(request, "operator")
    try:
        return store.delete_state(name)
    except KeyError:
        raise HTTPException(status_code=404, detail="No such state.")


@app.delete("/api/hosts/{target}")
def api_forget_target(target: str, request: Request) -> dict:
    """Stop configuring a host that is no longer in the fleet.

    Reported, about Flashback, as "there is no way to remove hosts" -- and this
    side is the quieter half of the same fault. The console draws its hosts from
    the Controller, so a decommissioned machine vanishes from every screen while
    its assignments stay here, invisible and still served to any agent that asks
    by that host id.

    Its RUNS are kept: they are what happened, not what was declared.
    """
    who = _require(request, "operator")
    if target.startswith("env:"):
        raise HTTPException(
            status_code=400,
            detail="That is an environment, not a host. Unassign its states "
                   "individually, or delete the state.")
    # A CHECK THAT CANNOT RUN MUST NOT BECOME A PERMISSION -- nor a refusal.
    # list_targets returns an empty host list on every failure, so "is it still
    # enrolled?" answers "no" exactly when the Controller cannot be asked.
    if controller.configured():
        hosts, _envs, note = controller.list_targets(who)
        if note:
            raise HTTPException(
                status_code=503,
                detail=f"The Controller could not be asked whether this host is "
                       f"still enrolled: {note}")
        if any(h.get("id") == target for h in hosts):
            raise HTTPException(
                status_code=409,
                detail="This host is still enrolled in the Controller. Unassign "
                       "the states you no longer want it to have, or disenroll "
                       "it first (SLEP's decom step does this).")
    try:
        return store.forget_target(target)
    except KeyError:
        raise HTTPException(status_code=404,
                            detail="Baseline has no assignments for that target.")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/assign")
def api_assign(request: Request, body: dict = Body(...)) -> dict:
    _require(request, "operator")
    target = (body.get("target") or "").strip()
    state_name = (body.get("state") or "").strip()
    if not target or not state_name:
        raise HTTPException(status_code=400, detail="target and state are both required.")
    if store.latest_state(state_name) is None:
        raise HTTPException(status_code=404, detail="No such state.")
    store.assign(target, state_name)
    return {"target": target, "states": store.states_for(target)}


@app.post("/api/unassign")
def api_unassign(request: Request, body: dict = Body(...)) -> dict:
    _require(request, "operator")
    store.unassign((body.get("target") or "").strip(), (body.get("state") or "").strip())
    return {"ok": True}


@app.get("/api/assignments")
def api_assignments(request: Request) -> dict:
    _require_read(request)
    return {"assignments": store.list_assignments()}


@app.post("/api/hosts/{target}/apply")
def api_apply(target: str, request: Request, body: dict = Body(default=None)) -> dict:
    """Ask the Controller to apply this target's desired state.

    Operator+, and the Controller re-checks that against the SAME human — this
    service proves who is asking, it does not vouch for them.
    """
    who = _require(request, "operator")
    preview = bool((body or {}).get("preview"))
    ok, message = controller.request_apply(who, target, preview=preview)
    if not ok:
        raise HTTPException(status_code=502, detail=message)
    return {"target": target, "preview": preview, "detail": message}


@app.post("/api/hosts/{host_id}/install-salt")
def api_install_salt(host_id: str, request: Request) -> dict:
    """Put Salt on one host.

    Baseline evaluates every declared state with `salt-call --local` on the
    host, so a host without Salt fails every apply — and the only thing the
    console could do about it was say so. Operator+, re-checked by the
    Controller against the same human.
    """
    who = _require(request, "operator")
    ok, message = controller.request_install_salt(who, host_id)
    if not ok:
        raise HTTPException(status_code=502, detail=message)
    return {"host_id": host_id, "detail": message}


@app.post("/api/prepare")
def api_prepare(request: Request, body: dict = Body(default={})) -> dict:
    """Prepare hosts for Baseline — put Salt on each one.

    Asked for as "There should be an Enrollment button in baseline to get the
    hosts prepared", after a state read "9 could not run" on nine hosts for one
    reason: Salt was on none of them. Baseline evaluates every declared state
    with `salt-call --local` ON the host, so Salt is a hard prerequisite of
    every host it manages — and the only cure in the product was a per-host
    button that appeared only AFTER a run had already failed there.

    An empty `hosts` means the whole fleet. Operator+, re-checked by the
    Controller against the same human.
    """
    who = _require(request, "operator")
    hosts = body.get("hosts") if isinstance(body, dict) else None
    ok, payload = controller.request_prepare(who, hosts or [])
    if not ok:
        raise HTTPException(status_code=502, detail=str(payload))
    return payload


@app.get("/api/logs")
def api_logs(request: Request, lines: int = Query(400, ge=1, le=5000)) -> dict:
    """What this service has been doing.

    Asked for as "There are no live logs that I have in the other apps". The
    Controller has an activity feed and its own service log; Baseline had
    neither, so when it said "could not run" on nine hosts there was nowhere to
    see what it had asked the Controller or what came back.

    READ role, the same as every other read here: an operator who can see the
    fleet's declared state can see what this service did about it. The ring
    redacts the gateway secret and the agent token before anything is kept, so
    what is served holds no credential.
    """
    _require_read(request)
    st = applog.stats()
    return {"log": applog.tail(lines), **st}


@app.get("/api/rules")
def api_rules(request: Request) -> dict:
    _require_read(request)
    rules = store.list_rules()
    for r in rules:
        r["describes"] = eda.describe(r)
    return {"rules": rules, "actions": list(eda.ACTIONS), "triggers": list(eda.TRIGGERS)}


@app.post("/api/rules")
def api_save_rule(request: Request, body: dict = Body(...)) -> dict:
    _require(request, "operator")
    name = (body.get("name") or "").strip()
    action = (body.get("action") or "notify").strip().lower()
    trigger = (body.get("trigger") or "changed").strip().lower()
    if not name:
        raise HTTPException(status_code=400, detail="a rule needs a name.")
    if action not in eda.ACTIONS:
        raise HTTPException(status_code=400,
                            detail=f"Unknown action. One of: {', '.join(eda.ACTIONS)}.")
    if trigger not in eda.TRIGGERS:
        raise HTTPException(status_code=400,
                            detail=f"Unknown trigger. One of: {', '.join(eda.TRIGGERS)}.")
    if action == "command" and not (body.get("argument") or "").strip():
        raise HTTPException(status_code=400,
                            detail="A 'command' rule with no command would fire and do nothing.")
    store.save_rule(name, (body.get("match") or "*").strip(), trigger, action,
                    (body.get("argument") or "").strip(), bool(body.get("enabled", True)))
    return {"ok": True}


@app.delete("/api/rules/{name}")
def api_delete_rule(name: str, request: Request) -> dict:
    _require(request, "operator")
    store.delete_rule(name)
    return {"ok": True}


@app.get("/api/runs")
def api_runs(request: Request, host_id: str = Query(default=""),
             limit: int = Query(default=50, le=500)) -> dict:
    _require_read(request)
    return {"runs": store.recent_runs(limit=limit, host_id=host_id),
            "drift": store.drift_summary()}


# --------------------------------------------------------------------------- #
# Agent-facing (the Controller)
# --------------------------------------------------------------------------- #
@app.get("/api/agent/desired")
def agent_desired(request: Request, host_id: str = Query(...),
                  environment: str = Query(default=""),
                  preview: bool = Query(default=False)) -> dict:
    """What this host must look like, and the command that makes it so.

    Returns one entry per assigned state. The Controller runs each command on
    the host through its own agent channel and posts the output back.
    """
    _require_agent(request)
    names = store.states_for(host_id)
    if environment:
        names += [n for n in store.states_for(f"env:{environment}") if n not in names]
    out = []
    for name in names:
        rec = store.latest_state(name)
        if rec is None:
            continue
        run_id = store.start_run(host_id, name, rec["version"], preview)
        out.append({
            "run_id": run_id,
            "state": name,
            "version": rec["version"],
            "preview": bool(preview),
            "command": salt.apply_command(rec["sls"], test=preview, state_name=name),
        })
    return {"host_id": host_id, "apply": out}


@app.post("/api/agent/result")
def agent_result(request: Request, body: dict = Body(...)) -> dict:
    """The salt-call output for one run. Parsed, stored, and run through the
    event rules — whose actions are returned for the Controller to carry out."""
    _require_agent(request)
    run_id = body.get("run_id")
    if not isinstance(run_id, int):
        raise HTTPException(status_code=400, detail="run_id is required.")
    parsed = salt.parse_return(body.get("output") or "")
    # Rules see only what actually happened. A preview changes nothing, so
    # firing "restart nginx" off a dry run would be a real restart for a change
    # that was never made.
    actions = [] if body.get("preview") else eda.evaluate(store.list_rules(), parsed)
    store.finish_run(run_id, parsed, actions)
    return {"run_id": run_id, "ok": parsed["ok"], "changed": parsed["changed"],
            "failed": parsed["failed"], "error": parsed["error"], "actions": actions}
