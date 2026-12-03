"""Sysible Linux Operations Platform — the updater sidecar.

SLOP Administration can rebuild and restart each product from the browser. Doing
that needs the host's Docker socket, which is root-equivalent on the host — so it
does NOT go to the IdP. The IdP terminates browser sessions and is the service an
attacker reaches first; giving it the socket would mean a flaw there is a root
shell on the host. Instead the socket lives here, in a service whose entire API
surface is:

    GET  /api/status          what is installed, and what is behind
    POST /api/update/{app}    update ONE product from a fixed allowlist
    GET  /api/job             how the running update is going

There is no endpoint that takes a path, a repository, a branch, an image or a
command. `app` is a key checked against apps.ALLOWLIST; everything else is
derived from configuration set on the host. Nothing runs through a shell.

The service is expose-only on the compose network (no published port) and every
request must carry the platform shared secret, so only the IdP — itself behind
the gateway's sign-in — can reach it.

It is still a privileged component. Treat a change here like a change to sudoers.
"""
from __future__ import annotations

import hmac
import os

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from . import apps, git, jobs, schedule

app = FastAPI(title="Sysible updater", docs_url=None, redoc_url=None, openapi_url=None)

# ---------------------------------------------------------------------------
# Request body cap. Same shape as Flashback's and the Visualizer's, which both
# had one while this service did not: without it an unauthenticated POST can make
# the process buffer an arbitrarily large body before any handler — and before any
# authentication — runs. Small here on purpose: everything this service accepts is
# a short form or a small JSON object.
# ---------------------------------------------------------------------------
_MAX_REQUEST_BYTES = int(os.environ.get("SYSIBLE_UPDATER_MAX_REQUEST_BYTES", str(256 * 1024)))


class _BodyLimitASGI:
    def __init__(self, app, max_bytes: int):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        for k, v in scope.get("headers") or []:
            if k == b"content-length" and v.isdigit() and int(v) > self.max_bytes:
                return await self._too_large(scope, send)
        body = bytearray()
        more_body = True
        while more_body:
            message = await receive()
            if message.get("type") == "http.disconnect":
                return
            body += message.get("body", b"")
            more_body = message.get("more_body", False)
            # A chunked body never declares its length, so the running total is
            # the only thing that can stop it.
            if len(body) > self.max_bytes:
                return await self._too_large(scope, send)
        sent = False

        async def replay_receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        await self.app(scope, replay_receive, send)

    async def _too_large(self, scope, send):
        async def _noop_receive():
            return {"type": "http.request", "body": b"", "more_body": False}
        await JSONResponse({"detail": "Request body too large."}, status_code=413)(
            scope, _noop_receive, send)


app.add_middleware(_BodyLimitASGI, max_bytes=_MAX_REQUEST_BYTES)


# ITS OWN SECRET, not the platform-wide one. Every service on this network carries
# SYSIBLE_SSO_SHARED_SECRET, and this service holds the host's Docker socket — so
# authenticating it with that shared value made a flaw in ANY of them (Flashback,
# the Visualizer, the gateway) one hop from a root shell: read the secret out of
# your own environment, POST here, done. SYSIBLE_UPDATER_SECRET is known only to
# the IdP and this service, so that hop does not exist.
#
# The fallback keeps an install that predates the split working rather than
# bricking its update button, but it restores the hop — so it says so, loudly and
# on every start, instead of degrading quietly.
_SECRET = os.environ.get("SYSIBLE_UPDATER_SECRET", "")
_SHARED_FALLBACK = not _SECRET
if _SHARED_FALLBACK:
    _SECRET = os.environ.get("SYSIBLE_SSO_SHARED_SECRET", "")
if not _SECRET:
    print("[sysible-updater] no SYSIBLE_UPDATER_SECRET and no SYSIBLE_SSO_SHARED_SECRET — "
          "every request will be refused (fail closed).", flush=True)
elif _SHARED_FALLBACK:
    print("[sysible-updater] SYSIBLE_UPDATER_SECRET is not set; falling back to the "
          "PLATFORM-WIDE SYSIBLE_SSO_SHARED_SECRET. Every service on this network holds "
          "that value, so any one of them can reach the Docker socket through this "
          "service. Re-run install.sh (or set SYSIBLE_UPDATER_SECRET in the SLOP .env "
          "and recreate idp + updater) to separate them.", flush=True)


def _authorized(request: Request) -> str:
    """The calling operator, or 401/503. The shared secret proves the call came
    from inside the platform; X-Sysible-User is recorded as the actor.

    Fails closed with no secret configured: an updater that accepted unauthenticated
    calls would be a remote root shell on the host.
    """
    if not _SECRET:
        raise HTTPException(status_code=503,
                            detail="Updater is not configured (no shared secret).")
    if not hmac.compare_digest(request.headers.get("x-sysible-auth", ""), _SECRET):
        raise HTTPException(status_code=401, detail="Not authorized.")
    # The IdP only calls this for a superuser; the role is carried so the refusal
    # is enforced on BOTH sides rather than trusting the caller's own check.
    if (request.headers.get("x-sysible-role") or "").strip().lower() != "superuser":
        raise HTTPException(status_code=403, detail="Updating requires a superuser.")
    return (request.headers.get("x-sysible-user") or "").strip() or "unknown"


@app.middleware("http")
async def _headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Cache-Control", "no-store")
    return resp


@app.get("/api/health")
def health() -> dict:
    return {"status": "ok", "service": "updater"}


@app.get("/api/status")
def status(request: Request, refresh: bool = False) -> dict:
    """What is installed and what is behind.

    `refresh=1` re-queries every remote instead of taking the memoised answer —
    the console's explicit "Check now". Without it the remote tip is cached
    briefly (see git.REMOTE_TTL), because Administration's header pill calls this
    on every page it renders and each product costs a network round-trip.
    """
    _authorized(request)
    # Every product, keyed, so the ONE row below can take each service's state
    # and each app's own version from the product that really owns it.
    managed = {}
    for key in apps.keys():
        root = apps.checkout_dir(key)
        compose = apps.compose_dir_for(key)
        managed[key] = {
            "root": root,
            "compose": compose,
            "services": jobs.services(compose) if compose else [],
            "git": (git.status(root, fresh=refresh) if root else {}),
            "dirty": (git.dirty(root) if root else False),
        }

    out = []
    for key in apps.row_keys():
        row = {"key": key, "label": apps.label(key),
               # Modules inside this checkout. Reported even when the product
               # is not installed here, so the screen can say "Flashback would
               # come with SLOP" rather than silently omitting it.
               "modules": apps.modules(key)}
        # Built from the platform's own tree: no checkout of its own to pull, no
        # compose project of its own to build. Its services ARE running — they
        # are services of SLOP's project — so this is emphatically not "not
        # installed", which is what every path below would have called it.
        if apps.is_vendored(key):
            row.update({
                "installed": True,
                "vendored": True,
                "checked": True,
                "available": False,
                "can_update": False,
                "dirty": False,
                "path": str(apps.vendored(key)),
                "reason": ("built from the Operations Platform's checkout — "
                           "updating the platform is what updates this"),
            })
            compose = apps.compose_dir_for(key)
            row["services"] = [
                svc for svc in (jobs.services(compose) if compose else [])
                if svc.get("service") in set(apps.module_keys(key))
            ]
            row["actions"] = []
            _attach_modules(row, key, compose)
            out.append(row)
            continue
        # ONE ROW NOW, so every fact on it is a fact about the PLATFORM, not
        # about one checkout. A host carrying the Controller, SLEP and Connect
        # but no SLOP checkout used to report the single row as "not
        # installed", which blanked a screen listing nine running services.
        present = [k for k in apps.keys() if apps.checkout_dir(k) is not None]
        if not present:
            # Not every SLOP host runs every product; say so plainly rather
            # than showing it as broken.
            row.update({"installed": False, "checked": False,
                        "reason": "not installed on this host"})
            out.append(row)
            continue
        # The row's own git facts come from SLOP's checkout when it is here,
        # and from the first product that IS here when it is not -- so a
        # platform installed without the SLOP checkout still reports as
        # checked rather than as never looked at.
        root = apps.checkout_dir(key) or apps.checkout_dir(present[0])
        row["installed"] = True
        # WHICH checkout this is. When a pull on the host disagrees with what this
        # panel says, the first thing to establish is whether they are even looking
        # at the same directory — SLEP_DIR and friends can point somewhere other
        # than /opt/sysible-src/<repo>.
        row["path"] = str(root)
        row.update(git.status(root, fresh=refresh))
        row["dirty"] = git.dirty(root)
        # Resolved ONCE: this used to be four separate probes of the filesystem
        # for every product on every call.
        compose = apps.compose_dir(root)
        row["can_update"] = bool(row.get("available")) and not row["dirty"] \
            and compose is not None
        if row["dirty"]:
            row["reason"] = ("the checkout has local changes to tracked files — "
                             f"`git -C {root} status` on the host shows them")
        elif compose is None:
            row["reason"] = "no compose file found in the checkout"
        # EVERY product's services, not just this row's. The row lists nine
        # services drawn from four compose projects -- on a split host the
        # Controller's containers are in its own project, and a `compose ps`
        # in SLOP's directory reports nothing about them. Gathered by service
        # name so each card finds its container wherever it actually runs.
        seen = set()
        services = []
        for owner in apps.keys():
            for svc in managed[owner]["services"]:
                name = svc.get("service") or ""
                if name and name not in seen:
                    seen.add(name)
                    services.append(svc)
        row["services"] = services

        # THE ROW'S UPDATE COVERS EVERY CHECKOUT. There is one row, so there is
        # one Update button, and it has to mean "bring this platform forward" --
        # not "bring SLOP forward and leave the Controller where it was", which
        # is the shape that made three pushed fixes invisible.
        behind, blocked, missing, unchecked = [], [], [], []
        for owner in apps.keys():
            m = managed[owner]
            if m["root"] is None:
                if apps.is_vendored(owner):
                    # NOT MISSING: built from the platform's own tree. It has no
                    # checkout of its own BY DESIGN -- SLOP's checkout IS its
                    # source, so SLOP's commit is its commit, there is nothing
                    # separate to pull, and it cannot be behind on its own.
                    #
                    # Reported from a host with all nine services Running:
                    #
                    #   Up to date at 34fec3a
                    #   not installed on this host: Sysible Controller, Sysible
                    #   Linux Engineering Platform, Sysible Connect
                    #
                    # directly above that row's own cards saying each of the
                    # three was Running, up 35 minutes, healthy. The one-row
                    # refactor moved the DISPLAY to a single row and left this
                    # scan walking all four keys, where "no checkout of its own"
                    # had meant "not installed" since the days when each product
                    # had a row of its own to say it in.
                    #
                    # The row loop below already guards this with is_vendored --
                    # and that guard is dead, because row_keys() returns ["slop"]
                    # and the three never reach it.
                    continue
                # NOT silently skipped. Under the old four-row screen a product
                # with no checkout had a row of its own that said "not
                # installed"; folded into one row it simply stopped being
                # mentioned, so a half-installed platform looked like a
                # complete one with fewer services. The row carries the list.
                missing.append(owner)
                continue
            if not m["git"].get("checked"):
                # "Could not check" is not "up to date". A checkout with no
                # upstream used to get its own row saying so; folded in, it
                # matched neither behind nor blocked and vanished -- leaving a
                # product nobody had looked at indistinguishable from one that
                # had been looked at and was current.
                unchecked.append(owner)
                continue
            if m["git"].get("available"):
                (blocked if m["dirty"] or m["compose"] is None else behind).append(owner)
        row["behind"] = behind
        row["blocked"] = blocked
        row["missing"] = missing
        row["unchecked"] = unchecked
        if behind or blocked:
            row["available"] = True
            row["can_update"] = bool(behind)
            parts = []
            if behind:
                parts.append("update available: "
                             + ", ".join(apps.label(k) for k in behind))
            if blocked:
                # WHY each one is blocked, not just that it is. "update
                # available but blocked: Controller" used to overwrite the
                # "local changes" line, so the one row said an update was
                # stuck and gave the operator nothing to act on.
                why = []
                for k in blocked:
                    m = managed[k]
                    cause = ("local changes to tracked files"
                             if m["dirty"] else "no compose file in the checkout")
                    why.append(f"{apps.label(k)} ({cause})")
                parts.append("update available but blocked: " + ", ".join(why))
            row["reason"] = " · ".join(parts)
        if unchecked:
            names = ", ".join(apps.label(k) for k in unchecked)
            row["checked"] = False
            row["reason"] = ((row.get("reason", "") + " · ") if row.get("reason") else "") \
                + f"could not check for updates: {names}"
        if missing:
            gone = ", ".join(apps.label(k) for k in missing)
            row["reason"] = ((row.get("reason", "") + " · ") if row.get("reason") else "") \
                + f"not installed on this host: {gone}"
        # Which lifecycle actions this product will accept. The GUI renders from
        # this rather than hard-coding the rules, so the refusal and the button
        # can never disagree.
        row["actions"] = [a for a in jobs.ACTIONS
                          if jobs.action_refusal(key, a) is None]
        # Same for each module's own section: its live state, taken from the one
        # `compose ps` already paid for above rather than a probe per module, and
        # the actions it will accept. A module key IS its compose service name,
        # which is what lets these two line up.
        _attach_modules(row, key, compose)
        out.append(row)
    return {
        "apps": out,
        "job": jobs.current(),
        # WHETHER THIS SERVICE IS SHARING THE PLATFORM-WIDE SECRET.
        #
        # True means SYSIBLE_UPDATER_SECRET is unset and we fell back to
        # SYSIBLE_SSO_SHARED_SECRET, which every service on this network holds --
        # so any one of them can reach the host's Docker socket through this
        # service. That was said once, on stdout, at start. Nobody reads a
        # container's stdout, and this is the one warning on the platform whose
        # consequence is root on the host, so Administration gets to show it.
        #
        # It took on sharper edges than it looks: the Connect terminal handed its
        # whole environment, that secret included, to any operator who opened a
        # shell -- so on a legacy install the chain ran operator -> `env` ->
        # POST here with X-Sysible-Role: superuser -> Docker socket. The terminal
        # leak is fixed; this is the other end of the same chain, and an operator
        # cannot act on it while it is only in a log.
        "shared_secret_fallback": _SHARED_FALLBACK,
    }


def _attach_modules(row: dict, key: str, compose) -> None:
    """Give each of a product's cards its live state and the actions it accepts.

    Taken from the one `compose ps` the caller already paid for rather than a
    probe per card. A module key IS its compose service name, which is what lets
    these two line up at all.

    The refusals go with them: WHY a card has fewer buttons than its neighbour,
    in the words of the table that refuses them. The console used to compose that
    sentence itself from a guess at which rule had fired.
    """
    by_service: dict[str, list[dict]] = {}
    for svc in row.get("services") or []:
        by_service.setdefault(svc.get("service") or "", []).append(svc)
    for mod in row["modules"]:
        mod["services"] = by_service.get(mod["key"], [])
        # Whose service this is. The row carries nine of them from four
        # products, so a card showing a version or offering an update has to
        # say whose -- and the per-product rows that used to carry that are
        # gone.
        mod["owner"] = apps.owner_of(mod["key"])
        mod["actions"] = (jobs.module_actions(key, mod["key"])
                          if compose is not None else [])
        mod["refusals"] = ({a: jobs.module_action_refusal(key, mod["key"], a)
                            for a in jobs.ACTIONS
                            if jobs.module_action_refusal(key, mod["key"], a)}
                           if compose is not None else {})


@app.get("/api/autoupdate")
def autoupdate_get(request: Request):
    """The automatic-update settings, and what the last run actually did."""
    _authorized(request)
    s = schedule.settings()
    nxt = schedule.next_run(s)
    return {"autoupdate": s,
            "next_run": nxt.timestamp() if nxt else None,
            "next_run_text": nxt.strftime("%A %d %B at %H:%M") if nxt else None}


@app.post("/api/autoupdate")
async def autoupdate_set(request: Request):
    """Change them. Superuser-gated at the IdP, like every other mutation here.

    Only the five settings are writable; `last` is the scheduler's own record of
    what happened and a caller must not be able to write a run that never
    happened into it.
    """
    actor = _authorized(request)
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Expected an object.")
    changes = {}
    if "enabled" in body:
        changes["enabled"] = bool(body["enabled"])
    if "include_platform" in body:
        changes["include_platform"] = bool(body["include_platform"])
    if "cadence" in body:
        if body["cadence"] not in schedule.CADENCES:
            raise HTTPException(status_code=400,
                                detail=f"cadence must be one of {schedule.CADENCES}")
        changes["cadence"] = body["cadence"]
    for name, hi in (("hour", 23), ("weekday", 6)):
        if name in body:
            try:
                val = int(body[name])
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail=f"{name} must be a number")
            if not 0 <= val <= hi:
                raise HTTPException(status_code=400,
                                    detail=f"{name} must be between 0 and {hi}")
            changes[name] = val
    s = schedule.save(changes)
    nxt = schedule.next_run(s)
    print(f"[sysible-updater] {actor} set automatic updates: "
          f"{'on' if s['enabled'] else 'off'}"
          + (f", next {nxt:%Y-%m-%d %H:%M}" if nxt else ""), flush=True)
    return {"autoupdate": s,
            "next_run": nxt.timestamp() if nxt else None,
            "next_run_text": nxt.strftime("%A %d %B at %H:%M") if nxt else None}


@app.on_event("startup")
def _start_scheduler() -> None:
    """Begin ticking once the service is up.

    Started here rather than at import so that reading this module -- which the
    tests do -- does not quietly start a thread that updates the host.
    """
    schedule.start()


@app.post("/api/update/{key}")
def update(key: str, request: Request):
    actor = _authorized(request)
    if key not in apps.ALLOWLIST:
        raise HTTPException(status_code=404, detail="Unknown product.")
    root = apps.checkout_dir(key)
    if root is None:
        raise HTTPException(status_code=409, detail="That product is not installed here.")
    if git.dirty(root):
        raise HTTPException(status_code=409,
                            detail="That checkout has local changes — a pull would "
                                   "overwrite them. Resolve it on the host first.")
    compose = apps.compose_dir(root)
    if compose is None:
        raise HTTPException(status_code=409, detail="No compose file in that checkout.")
    started, message = jobs.start(key, root, compose, actor)
    if not started:
        raise HTTPException(status_code=409, detail=message)
    print(f"[sysible-updater] {actor} started an update of {key} ({root})", flush=True)
    return {"started": True, "message": message}


@app.post("/api/update-all")
def update_all(request: Request):
    """Update every product that CAN be updated, in one sequential job.

    The caller does not choose the list — this works it out from the same checks
    the status endpoint renders, so "update all" can never reach a product the
    console is refusing to update, and the key still only ever comes from the
    allowlist.
    """
    actor = _authorized(request)
    items, skipped = [], []
    for key in apps.keys():
        root = apps.checkout_dir(key)
        if root is None:
            continue
        st = git.status(root)
        compose = apps.compose_dir(root)
        if not st.get("available"):
            continue
        if git.dirty(root) or compose is None:
            skipped.append(key)
            continue
        items.append((key, root, compose))
    # SLOP last, always: updating it recreates the gateway, this console and the
    # updater itself, so anything queued behind it would be killed mid-pull.
    items.sort(key=lambda it: it[0] in jobs.SELF_AFFECTING)
    if not items:
        raise HTTPException(status_code=409,
                            detail=("Nothing can be updated right now."
                                    + (f" Blocked: {', '.join(skipped)}." if skipped else "")))
    started, message = jobs.start_many(items, actor)
    if not started:
        raise HTTPException(status_code=409, detail=message)
    names = ", ".join(apps.label(k) for k, _r, _c in items)
    print(f"[sysible-updater] {actor} started an update of {names}", flush=True)
    return {"started": True, "message": message,
            "products": [k for k, _r, _c in items], "skipped": skipped}


@app.post("/api/action/{key}/{action}")
def action(key: str, action: str, request: Request):
    """Restart / stop / start / recreate one product's containers.

    So a wedged service can be recovered from the console instead of needing a
    shell on the host. `action` is looked up in a fixed table — it never reaches
    a shell, and no part of the argv comes from the request."""
    actor = _authorized(request)
    if key not in apps.ALLOWLIST:
        raise HTTPException(status_code=404, detail="Unknown product.")
    if action not in jobs.ACTIONS:
        raise HTTPException(status_code=404, detail="Unknown action.")
    refusal = jobs.action_refusal(key, action)
    if refusal:
        raise HTTPException(status_code=409, detail=refusal)
    root = apps.checkout_dir(key)
    if root is None:
        raise HTTPException(status_code=409, detail="That product is not installed here.")
    compose = apps.compose_dir(root)
    if compose is None:
        raise HTTPException(status_code=409, detail="No compose file in that checkout.")
    started, message = jobs.start_action(key, action, compose, actor)
    if not started:
        raise HTTPException(status_code=409, detail=message)
    print(f"[sysible-updater] {actor} started {action} of {key} ({compose})", flush=True)
    return {"started": True, "message": message}


@app.post("/api/action/{key}/{module}/{action}")
def module_action(key: str, module: str, action: str, request: Request):
    """Restart / stop / start / recreate ONE service inside a product's stack.

    This is what the Flashback and Baseline sections of the updates screen drive,
    so a single wedged module can be recovered without restarting the platform
    around it. `module` is looked up in apps.MODULES and `action` in jobs.ACTIONS
    — both fixed tables — so neither the service name nor any part of the argv
    ever comes from the request. There is deliberately no per-module UPDATE: the
    whole stack is one git checkout built by one compose file."""
    actor = _authorized(request)
    if key not in apps.ALLOWLIST:
        raise HTTPException(status_code=404, detail="Unknown product.")
    if not apps.is_module(key, module):
        raise HTTPException(status_code=404, detail="Unknown module.")
    if action not in jobs.ACTIONS:
        raise HTTPException(status_code=404, detail="Unknown action.")
    refusal = jobs.module_action_refusal(key, module, action)
    if refusal:
        raise HTTPException(status_code=409, detail=refusal)
    root = apps.checkout_dir(key)
    if root is None:
        raise HTTPException(status_code=409, detail="That product is not installed here.")
    compose = apps.compose_dir(root)
    if compose is None:
        raise HTTPException(status_code=409, detail="No compose file in that checkout.")
    started, message = jobs.start_module_action(key, module, action, compose, actor)
    if not started:
        raise HTTPException(status_code=409, detail=message)
    print(f"[sysible-updater] {actor} started {action} of {key}/{module} ({compose})",
          flush=True)
    return {"started": True, "message": message}


@app.get("/api/job")
def job(request: Request, tail: int = 200):
    _authorized(request)
    j = jobs.current()
    if not j:
        return JSONResponse({"job": None})
    tail = max(1, min(int(tail), jobs.MAX_LOG_LINES))
    j["log"] = j["log"][-tail:]
    return {"job": j}
