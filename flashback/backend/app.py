"""Sysible Flashback — the standalone SLOP module (FastAPI service).

A config "time machine": host agents POST snapshots of their tracked config files;
Flashback stores every CHANGED version content-deduplicated, and lets an operator
browse each host's files, diff any two versions, download one, or restore one
(queued for the host's agent to write back). Fronted by the SLOP gateway at
/flashback with the shared SSO identity; agents authenticate with a bearer token.

Endpoints
  Browser (SSO identity via the gateway; auditor read-only):
    GET  /                                  the console (server-rendered UI)
    GET  /api/health                        liveness for the portal dot
    GET  /api/whoami                        the caller's identity/role
    GET  /api/hosts                         hosts + file/version counts
    GET  /api/hosts/{h}/files               tracked files for a host
    GET  /api/hosts/{h}/versions?path=      version timeline of a file
    GET  /api/hosts/{h}/download?path=&sha= raw content of one version
    GET  /api/hosts/{h}/diff?path=&a=&b=    unified diff between two versions
    POST /api/hosts/{h}/restore             queue a restore (operator+ only)
    GET  /api/hosts/{h}/restores            recent restore activity
  Agent (bearer token):
    POST /api/agent/snapshot                ingest a capture snapshot
    GET  /api/agent/restores?host_id=       pending restores to apply
    GET  /api/agent/restores/{id}/payload?host_id=  the bytes to write
    POST /api/agent/restores/{id}/ack?host_id=      mark applied/failed
"""
from __future__ import annotations

import base64
import logging

from fastapi import Body, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from . import applog, controller, env, identity, platform, store, ui

# THE RING GOES UP AT IMPORT, not at startup: uvicorn logs its own startup, and
# a ring attached afterwards would miss the one stretch of log an operator most
# wants after a service refuses to come up.
applog.install("sysible.flashback")
_log = logging.getLogger("sysible.flashback")

app = FastAPI(title="Sysible Flashback", docs_url=None, redoc_url=None, openapi_url=None)


# Bound request bodies: snapshots carry file content, so an unbounded POST could
# exhaust memory. 64 MiB default (a full /etc snapshot is well under this),
# overridable. Enforced against ACTUAL streamed bytes, not just Content-Length (a
# Content-Length-only check is bypassable with Transfer-Encoding: chunked).
_MAX_REQUEST_BYTES = int(env.getenv("MAX_REQUEST_BYTES", str(64 * 1024 * 1024)))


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
        await JSONResponse({"detail": "Request body too large."}, status_code=413)(scope, _noop_receive, send)


app.add_middleware(_BodyLimitASGI, max_bytes=_MAX_REQUEST_BYTES)


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    # Defense-in-depth headers. The lone frame-ancestors CSP blocks clickjacking of
    # the restore controls without restricting the console's own fetch()/resources;
    # the gateway also stamps these, but this covers a standalone/direct deploy too.
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    resp.headers.setdefault("Content-Security-Policy", "frame-ancestors 'self'")
    if request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").split(",")[0].strip() == "https":
        resp.headers.setdefault("Strict-Transport-Security", "max-age=63072000; includeSubDomains")
    return resp


@app.on_event("startup")
def _startup() -> None:
    identity._warn_if_agent_port_is_wide_open()
    # Settings left under the short-lived SYSIBLE_BASELINE_* spelling are not
    # read, and the default agent token is empty, which fails closed. A service
    # that backs nothing up while looking healthy is the failure this prevents.
    orphans = env.warn_about_orphans()
    if orphans:
        print(orphans, flush=True)
    store.init_db()
    notice = identity.startup_notice()
    print(notice, flush=True)
    _log.info("Flashback started \u2014 %s", " ".join(str(notice).split()))


# --------------------------------------------------------------------------- #
# Identity helpers
# --------------------------------------------------------------------------- #
def _wants_html(request: Request) -> bool:
    """True for a browser navigation, as opposed to the console's own fetch() or an
    agent. Chooses only the ERROR REPRESENTATION — never authorization."""
    return "text/html" in (request.headers.get("accept") or "")


@app.exception_handler(HTTPException)
async def _http_error(request: Request, exc: HTTPException):
    """Refuse in the representation the caller can actually read.

    A browser that follows the portal tile and gets a bare
    `{"detail":"Not signed in."}` has no way to tell a direct hit apart from a
    gateway that isn't stamping identity — it just looks like "Flashback does
    nothing". On 401/403 a navigation gets the diagnostic page instead, naming
    which wiring fault occurred (identity.deny_reason leaks nothing secret).
    API and agent callers keep the JSON contract unchanged.
    """
    if exc.status_code in (401, 403) and _wants_html(request):
        code, why = identity.deny_reason(request)
        if not why:                       # denied for a role reason, not a wiring one
            why = str(exc.detail)
        return HTMLResponse(ui.denied_page(why, code, exc.status_code),
                            status_code=exc.status_code, headers=exc.headers or {})
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code,
                        headers=exc.headers or {})


def _require_identity(request: Request) -> identity.Identity:
    who = identity.current(request)
    if who is None:
        raise HTTPException(status_code=401, detail="Not signed in.")
    return who


def _require_writer(request: Request) -> identity.Identity:
    who = _require_identity(request)
    if not who.can_write:
        raise HTTPException(status_code=403, detail="Read-only role — a restore needs operator access.")
    return who


def _require_agent(request: Request) -> None:
    if identity.agent_auth_ok(request):
        return
    if not identity.agent_configured():
        # Distinguish the two faults. Silently refusing an unconfigured install
        # looks identical to a wrong token, and this is exactly the wiring an
        # operator gets wrong when nothing ever appears in the console.
        raise HTTPException(
            status_code=503,
            detail="Flashback has no agent token configured, so it cannot accept "
                   "snapshots. Set SYSIBLE_FLASHBACK_AGENT_TOKEN on this service "
                   "and give the same value to the Controller.")
    raise HTTPException(status_code=401, detail="Invalid or missing agent token.")


# --------------------------------------------------------------------------- #
# Console + liveness
# --------------------------------------------------------------------------- #
@app.get("/", response_class=HTMLResponse)
def console(request: Request):
    who = _require_identity(request)
    return HTMLResponse(ui.page(who.user, who.role, who.can_write))


@app.get("/favicon.svg", include_in_schema=False)
def favicon() -> Response:
    """The tab icon. Public and unauthenticated on purpose: the browser fetches it
    for the REFUSAL page too, which is served to callers who have no identity yet
    — and an icon is not a secret. The pages reference it RELATIVELY, so it
    resolves under whatever prefix the gateway serves this app at
    (/flashback/favicon.svg) and standalone at the root alike."""
    return Response(
        content=ui.FAVICON_SVG,
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/api/health")
def health() -> dict:
    return {"status": "ok", "service": "flashback"}


@app.get("/api/whoami")
def whoami(request: Request) -> dict:
    who = _require_identity(request)
    return {"user": who.user, "role": who.role, "can_write": who.can_write}


# --------------------------------------------------------------------------- #
# Browse / diff / download / restore  (SSO identity)
# --------------------------------------------------------------------------- #
@app.get("/api/hosts")
def api_hosts(request: Request) -> dict:
    """Hosts with stored history, PLUS the Controller's enrolled agent hosts that
    have not reported one yet. Showing only the former made a fleet that is wired
    correctly but has not captured yet look identical to one that is broken."""
    who = _require_identity(request)
    hosts = store.list_hosts()
    # "Backed up" means THIS HOST HAS CONFIG HISTORY, not merely that the store
    # has heard of it. Restore points register a host in the same table, so a
    # box whose only capture is a whole-machine point used to be reported as
    # backed up and then open onto an empty file column. Count the versions.
    points = store.restore_point_counts()
    for h in hosts:
        h["backed_up"] = bool(h.get("versions"))
        h["points"] = int(points.get(h["host_id"], 0))
    known = {h["host_id"] for h in hosts}
    fleet, note, cbcfg = controller.list_hosts(who)
    for h in fleet:
        if h["host_id"] in known:
            continue
        hosts.append({"host_id": h["host_id"], "label": h["label"], "last_ts": None,
                      "files": 0, "versions": 0, "backed_up": False, "points": 0,
                      "environment": h.get("environment") or "",
                      "address": h.get("address") or ""})
    # Environment for hosts that DO have history too, so the grouping is complete.
    envs = {h["host_id"]: (h.get("environment") or "") for h in fleet}
    addrs = {h["host_id"]: (h.get("address") or "") for h in fleet}
    # Whether each host's agent asks for config-backup work at all. This is what
    # lets a host that never captures say WHY: an agent that has never asked is
    # running a build without config backup, and no amount of waiting or pressing
    # "Back up now" will change that.
    capable = {h["host_id"]: h.get("capture_capable") for h in fleet}
    onlines = {h["host_id"]: h.get("online") for h in fleet}
    for h in hosts:
        h.setdefault("environment", "")
        h.setdefault("address", "")
        h["environment"] = h["environment"] or envs.get(h["host_id"], "")
        h["address"] = h["address"] or addrs.get(h["host_id"], "")
        # A host with stored history has demonstrably captured, so it is capable
        # whatever the fleet list says (the Controller may not have seen a poll
        # since it last restarted).
        h["capture_capable"] = bool(h.get("backed_up")) or bool(capable.get(h["host_id"]))
        h["online"] = onlines.get(h["host_id"])
    for h in hosts:
        h.setdefault("points", 0)
    # STILL IN THE FLEET, OR LEFT OVER? Said here rather than inferred in the
    # console from `online`, which is None both for a host the Controller has
    # never heard of and for every host when the Controller cannot be reached --
    # so a console guessing from it would offer to forget the whole fleet during
    # an outage. `fleet_known` is what makes the answer trustworthy: with no
    # Controller configured there is nothing to be enrolled in, so a stored host
    # is a leftover by definition; with one, the fleet has to have been read.
    fleet_known = (not controller.configured()) or note is None
    fleet_ids = {h["host_id"] for h in fleet}
    for h in hosts:
        h["enrolled"] = h["host_id"] in fleet_ids
    hosts.sort(key=lambda h: (not (h["backed_up"] or h.get("points")),
                              (h.get("label") or "").lower()))
    # When the CONTROLLER itself has no Flashback wiring, no host can ever
    # capture and the per-host signal is meaningless — every agent reads as a
    # stale build. Say that once, at the top, and suppress the per-host verdict
    # rather than sending the operator to update agents that are already current.
    controller_blocked = cbcfg.get("configured") is False
    if controller_blocked:
        for h in hosts:
            if not h.get("backed_up"):
                h["capture_capable"] = None      # unknown — the fault is upstream
    return {"hosts": hosts, "note": note, "fleet_known": fleet_known,
            "can_request": controller.configured() and not controller_blocked,
            "config_backup_configured": cbcfg.get("configured"),
            "config_backup_reason": cbcfg.get("reason")}


@app.get("/api/compare/paths")
def api_compare_paths(request: Request) -> dict:
    """Paths worth comparing, most-shared first."""
    _require_identity(request)
    return {"paths": store.paths_across_hosts()}


@app.get("/api/compare")
def api_compare(request: Request, path: str = Query(...),
                flashback: str = Query(default="")) -> dict:
    """Is this file the same across the fleet? Compared by content hash against
    a flashback host, so it is a lookup rather than a diff of every pair."""
    who = _require_identity(request)
    out = store.compare_path(path, flashback or None)
    # "No copy stored" must cover the whole FLEET, not just hosts that already
    # have some history. A host enrolled but never captured is exactly the one an
    # operator needs to see here, and the store cannot know about it.
    have = {out["flashback"]["host_id"]} if out.get("flashback") else set()
    have |= {h["host_id"] for h in out.get("hosts") or []}
    fleet, _note, _cb = controller.list_hosts(who)
    known = {m["host_id"] for m in out.get("missing") or []}
    for h in fleet:
        if h["host_id"] not in have and h["host_id"] not in known:
            out.setdefault("missing", []).append(
                {"host_id": h["host_id"], "label": h.get("label") or h["host_id"]})
    out["missing"] = sorted(out.get("missing") or [],
                            key=lambda m: (m.get("label") or "").lower())
    return out


@app.get("/api/compare/diff", response_class=PlainTextResponse)
def api_compare_diff(request: Request, path: str = Query(...),
                     a: str = Query(...), b: str = Query(...)):
    """The diff for one pair, fetched only when an operator opens it."""
    _require_identity(request)
    d = store.diff_across_hosts(path, a, b)
    if d is None:
        raise HTTPException(status_code=404,
                            detail="One of those hosts has no stored version of that path.")
    return d or "(identical)"


@app.post("/api/backup-now")
def api_backup_now_many(request: Request, body: dict = Body(default=None)) -> dict:
    """Back up several hosts, or the whole tracked fleet.

    Best-effort per host: one unreachable host must not cost the rest, so each
    result is reported and nothing aborts the batch."""
    who = _require_identity(request)
    if not who.can_write:
        raise HTTPException(status_code=403,
                            detail="Requesting a backup needs operator or superuser.")
    ids = (body or {}).get("host_ids")
    if ids == "all" or not ids:
        fleet, _note, _cb = controller.list_hosts(who)
        ids = [h["host_id"] for h in fleet] or [h["host_id"] for h in store.list_hosts()]
    if not isinstance(ids, list):
        raise HTTPException(status_code=400, detail="host_ids must be a list, or \"all\".")
    ids = [str(i) for i in ids if str(i).strip()][:500]
    if not ids:
        raise HTTPException(status_code=409, detail="No hosts to back up.")
    ok, failed = [], []
    for hid in ids:
        good, message = controller.request_capture(who, hid)
        (ok if good else failed).append({"host_id": hid, "message": message})
    store.log_audit(who.user, "request-backup",
                    f"{len(ok)} host(s) requested, {len(failed)} failed")
    # NOTHING was requested. This used to return 200 with "Requested on 0 host(s)
    # — each captures on its next check-in", which the console renders as an
    # ordinary status line because the HTTP call succeeded. Pressing "Back up all"
    # against a Controller that is down therefore looked calm and reassuring while
    # backing up precisely nothing — the whole of "Flashback isn't backing things
    # up". A batch in which every host failed is a failed request, and has to
    # arrive as one.
    if failed and not ok:
        # 400 when every id was rejected here (the caller's fault), 502 when the
        # Controller could not be asked (not the caller's) — the two send an
        # operator to different machines.
        bad_ids = all(f["message"] == controller.INVALID_HOST_ID for f in failed)
        raise HTTPException(
            status_code=400 if bad_ids else 502,
            detail="No host could be asked to back up: "
                   + (failed[0]["message"] or "the request was refused")
                   + (f" (and {len(failed) - 1} more)" if len(failed) > 1 else ""))
    return {"requested": len(ok), "failed": failed,
            # Only promise a capture for hosts that were actually asked.
            "message": (f"Requested on {len(ok)} host(s) — each captures on its next "
                        "check-in (within a minute).")
                       + (f" {len(failed)} could NOT be asked." if failed else "")}


@app.post("/api/hosts/{host_id}/backup-now")
def api_backup_now(host_id: str, request: Request) -> dict:
    """"Back up now" for one host. Write action, so operator or superuser only —
    the same gate as queueing a restore."""
    who = _require_identity(request)
    if not who.can_write:
        raise HTTPException(status_code=403,
                            detail="Requesting a backup needs operator or superuser.")
    ok, message = controller.request_capture(who, host_id)
    if not ok:
        raise HTTPException(status_code=502, detail=message)
    store.log_audit(who.user, "request-backup", host_id)
    return {"requested": True, "message": message}


@app.get("/api/hosts/{host_id}/files")
def api_files(request: Request, host_id: str) -> list:
    _require_identity(request)
    return store.list_files(host_id)


@app.get("/api/hosts/{host_id}/versions")
def api_versions(request: Request, host_id: str, path: str = Query(...)) -> list:
    _require_identity(request)
    return store.list_versions(host_id, path)


@app.get("/api/hosts/{host_id}/download")
def api_download(request: Request, host_id: str, path: str = Query(...), sha: str = Query(...)):
    _require_identity(request)
    data = store.version_content(host_id, path, sha)
    if data is None:
        raise HTTPException(status_code=404, detail="No such version.")
    name = path.rstrip("/").split("/")[-1] or "file"
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{name}.{sha[:8]}"'},
    )


# How much of a file is rendered inline. A config this big is pathological, and a
# browser asked to lay out megabytes of <pre> stops responding — the download is
# still right there for the whole thing.
_VIEW_MAX = 512 * 1024


@app.get("/api/hosts/{host_id}/view")
def api_view(request: Request, host_id: str, path: str = Query(...), sha: str = Query(...)) -> dict:
    """One version's content, as JSON, for reading in the browser.

    JSON rather than serving the bytes: a stored config is somebody else's file,
    and handing it back as a document the browser renders would run whatever is in
    it on this origin. The console puts the text in a <pre> via textContent, so it
    is read as text no matter what it contains. (That is also why /download sets
    octet-stream and an attachment disposition.)
    """
    _require_identity(request)
    data = store.version_content(host_id, path, sha)
    if data is None:
        raise HTTPException(status_code=404, detail="No such version.")
    size = len(data)
    # A NUL in the first block is the usual tell, and the only one that matters
    # here: showing a binary as replacement characters helps nobody.
    if b"\x00" in data[:8192]:
        return {"binary": True, "size": size, "truncated": False, "text": "", "lines": 0}
    head = data[:_VIEW_MAX]
    text = head.decode("utf-8", "replace")
    return {"binary": False, "size": size, "truncated": size > _VIEW_MAX,
            "text": text, "lines": text.count("\n") + (0 if text.endswith("\n") else 1)}


@app.get("/api/hosts/{host_id}/diff")
def api_diff(request: Request, host_id: str, path: str = Query(...),
             a: str = Query(...), b: str = Query(...)) -> dict:
    _require_identity(request)
    diff = store.diff_versions(host_id, path, a, b)
    if diff is None:
        raise HTTPException(status_code=404, detail="One or both versions not found for this file.")
    return {"host_id": host_id, "path": path, "a": a, "b": b, "diff": diff}


@app.post("/api/hosts/{host_id}/restore")
def api_restore(request: Request, host_id: str, body: dict = Body(...)) -> dict:
    who = _require_writer(request)
    path = str((body or {}).get("path") or "").strip()
    sha = str((body or {}).get("sha") or "").strip()
    if not path or not sha:
        raise HTTPException(status_code=400, detail="path and sha are required.")
    try:
        return store.queue_restore(host_id, path, sha, who.user)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.delete("/api/hosts/{host_id}")
def api_delete_host(host_id: str, request: Request) -> dict:
    """Forget a host: its history, its restore points, and the bytes nothing
    else shares. Reported as "there is no way to remove hosts from flashback".

    REFUSED WHILE THE HOST IS STILL ENROLLED. The list is stored history UNION
    the Controller's fleet, so forgetting an enrolled host deletes its history
    and leaves the row -- it reappears empty, and reappears with history again
    at the next capture. That reads as "the delete did not work", when what
    actually happened is worse: the backups are gone and the host is still
    there. Decommission it in the Controller first; that is the order the
    product already works in, and SLEP's decom step does it for you.
    """
    who = _require_writer(request)
    # A CHECK THAT CANNOT RUN MUST NOT BECOME A PERMISSION. Every failure path in
    # controller.list_hosts returns an EMPTY list with a note -- unreachable,
    # refused, HTTP 500, malformed -- so reading "is it enrolled?" off the list
    # alone would answer "no" precisely when the Controller is down, and delete
    # the backups of a host that is still in the fleet. The NOTE is what makes
    # those answerable: it is set on every one of those paths and on none of the
    # successful ones.
    #
    # The configured() gate is narrower than it looks, and is here for the one
    # case the note cannot express: a Flashback with no Controller wired at all
    # still reports a reason when httpx is missing from the image, and refusing
    # to forget a host because of a dependency that only the host IMPORT needs
    # would be a refusal with nothing behind it. Standalone, nothing can
    # contradict us, so nothing is asked.
    if controller.configured():
        fleet, note, _cfg = controller.list_hosts(who)
        if note:
            raise HTTPException(
                status_code=503,
                detail=f"The Controller could not be asked whether this host is "
                       f"still enrolled, and removing it would delete its backups: "
                       f"{note}")
        if any(h.get("host_id") == host_id for h in fleet):
            raise HTTPException(
                status_code=409,
                detail="This host is still enrolled in the Controller, so removing "
                       "it here would delete its backups and leave the host on the "
                       "list. Disenroll it in the Controller first (SLEP's decom "
                       "step does this), then remove it here.")
    try:
        gone = store.delete_host(host_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Flashback has nothing stored for that host.")
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    store.log_audit(who.user, "host.delete",
                    f"{host_id} files={gone['files']} versions={gone['versions']} "
                    f"points={gone['points']}")
    return {"ok": True, **gone}


@app.get("/api/logs")
def api_logs(request: Request, lines: int = Query(400, ge=1, le=5000)) -> dict:
    """What this service has been doing.

    Asked for as "There are no live logs that I have in the other apps". The
    Controller has an activity feed and its own service log; Flashback had an
    audit trail of WHAT was restored but nothing about what the service itself
    was doing, or why a capture never happened.

    Any signed-in identity, like the audit trail beside it — this is oversight
    data. The ring redacts the gateway secret and the agent token before
    anything is kept, so what is served holds no credential.
    """
    _require_identity(request)
    return {"log": applog.tail(lines), **applog.stats()}


@app.get("/api/audit")
def api_audit(request: Request, limit: int = Query(100, ge=1, le=500),
              since_id: int = Query(0, ge=0)) -> dict:
    """The audit trail (who restored/queued what). Readable by any signed-in
    identity incl. auditor — it is oversight data. Consumed by Sysible Visualizer."""
    _require_identity(request)
    return {"entries": store.list_audit(limit, since_id)}


@app.get("/api/hosts/{host_id}/restores")
def api_restore_activity(request: Request, host_id: str) -> list:
    _require_identity(request)
    return store.recent_restores(host_id)


# --------------------------------------------------------------------------- #
# Agent side  (bearer token)
# --------------------------------------------------------------------------- #
@app.post("/api/platform/snapshot")
def platform_snapshot(request: Request, body: dict = Body(default=None)) -> dict:
    """Capture the SLOP platform's own configuration.

    Agent-token authenticated like the host snapshot routes, because the caller
    is `sysible_ctl`, not a browser — and because what it stores describes the
    whole stack.

    The CALLER supplies the volume inventory, deliberately. Flashback does not
    shell out to docker and does not hold the docker socket, which is a
    root-equivalent grant it has no other reason to want.
    """
    _require_agent(request)
    body = body or {}
    root = (body.get("root") or "/slop").strip()
    volumes = body.get("volumes") if isinstance(body.get("volumes"), dict) else None
    files = platform.collect(root, volumes)
    if not files:
        raise HTTPException(status_code=400,
                            detail=f"Nothing to capture under {root!r}.")
    out = store.ingest_snapshot(platform.PLATFORM_ID, platform.PLATFORM_LABEL, files)
    out["covers"] = [f["path"] for f in files]
    return out


@app.post("/api/agent/snapshot")
def agent_snapshot(request: Request, body: dict = Body(...)) -> dict:
    _require_agent(request)
    host_id = str((body or {}).get("host_id") or "").strip()
    label = str((body or {}).get("label") or "")
    raw_files = (body or {}).get("files") or []
    files = []
    for f in raw_files:
        path = str(f.get("path") or "").strip()
        if not path:
            continue
        if "content_b64" in f:
            try:
                content = base64.b64decode(f["content_b64"])
            except Exception:
                raise HTTPException(status_code=400, detail=f"bad base64 for {path}")
        else:
            content = f.get("content", "")
        # Carry the mode through. This reshape kept path and content only, so a
        # mode the agent had sent was dropped one hop before the store -- and a
        # restore that recreates a missing file had nothing to take it from.
        raw_mode = f.get("mode")
        files.append({"path": path, "content": content,
                      "mode": raw_mode if isinstance(raw_mode, int) else 0})
    try:
        return store.ingest_snapshot(host_id, label, files)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# --------------------------------------------------------------------------- #
# Restore points — a whole machine, captured from inside it
# --------------------------------------------------------------------------- #
# Four steps, because a filesystem does not fit in a request. The config
# snapshot route above posts every file base64'd in one body and is capped at
# a few MiB; a machine is gigabytes across a hundred thousand files, and no
# cap would make that shape sane — the body is assembled in memory at both
# ends.
#
#   open     name it, get an id
#   manifest describe entries in chunks; be told which hashes are NEW
#   blobs    upload exactly those
#   seal     refuse unless every byte arrived
#
# The reply to `manifest` is where the disk and the wire are both saved: the
# store is content-addressed, so "new" means new to the WHOLE store — not to
# this host. A second point on an unchanged host, or the tenth identical VM,
# uploads nothing at all.
@app.post("/api/agent/restore-point/open")
def agent_rp_open(request: Request, body: dict = Body(...)) -> dict:
    _require_agent(request)
    b = body or {}
    try:
        pid = store.open_restore_point(str(b.get("host_id") or ""),
                                       str(b.get("label") or ""),
                                       roots=str(b.get("roots") or ""),
                                       note=str(b.get("note") or ""),
                                       # The HOST's name, not the point's. The
                                       # Controller knows the hostname and sends
                                       # it; without it the host is registered
                                       # under its id, never under "before the
                                       # upgrade".
                                       host_label=str(b.get("host_label") or ""))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"point_id": pid}


@app.post("/api/agent/restore-point/manifest")
def agent_rp_manifest(request: Request, body: dict = Body(...)) -> dict:
    """One chunk of the manifest. Replies with the hashes we do not have."""
    _require_agent(request)
    try:
        return store.add_restore_point_entries(int((body or {}).get("point_id") or 0),
                                               (body or {}).get("entries") or [],
                                               (body or {}).get("drop") or [],
                                               host_id=str((body or {}).get("host_id") or ""))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/agent/restore-point/blobs")
def agent_rp_blobs(request: Request, body: dict = Body(...)) -> dict:
    """Content for the hashes the manifest step asked for, and only those."""
    _require_agent(request)
    # THE POINT MUST BE THE CALLER'S, like every other write step. Without it
    # this accepted content for any point from any host -- harmless on its own
    # (a blob is only reachable through a manifest entry naming its hash, and
    # those are bound now) but it is also an unbounded write into a store every
    # host shares.
    try:
        store.assert_point_owner(int((body or {}).get("point_id") or 0),
                                 str((body or {}).get("host_id") or ""))
    except ValueError as e:
        raise HTTPException(status_code=403, detail=str(e))
    stored = 0
    for b in (body or {}).get("blobs") or []:
        sha = str(b.get("sha256") or "")
        try:
            content = base64.b64decode(b.get("content_b64") or "")
        except Exception:
            raise HTTPException(status_code=400,
                                detail=f"bad base64 for {sha[:12] or '(no digest)'}")
        try:
            store.put_blob(sha, content)
        except ValueError as e:
            # The digest did not match. Never silently accept it: this store is
            # content-ADDRESSED, so a blob under the wrong hash poisons every
            # manifest on every host that ever names it.
            raise HTTPException(status_code=400, detail=str(e))
        stored += 1
    return {"stored": stored}


@app.post("/api/agent/restore-point/fail")
def agent_rp_fail(request: Request, body: dict = Body(...)) -> dict:
    """The agent gave up on this capture, and says why.

    Without this a capture that died left its point OPEN and the console said
    "capturing…" over it forever. The agent knew -- every failure path in
    _rp_capture returns a sentence -- and the sentence went to a log file on
    the host nobody was reading.
    """
    _require_agent(request)
    try:
        return store.fail_restore_point(int((body or {}).get("point_id") or 0),
                                        str((body or {}).get("reason") or ""),
                                        host_id=str((body or {}).get("host_id") or ""))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/agent/restore-point/seal")
def agent_rp_seal(request: Request, body: dict = Body(...)) -> dict:
    _require_agent(request)
    try:
        return store.seal_restore_point(int((body or {}).get("point_id") or 0),
                                        host_id=str((body or {}).get("host_id") or ""))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/hosts/{host_id}/restore-point")
def api_capture_restore_point(host_id: str, request: Request) -> dict:
    """Capture a whole machine, now. OPERATOR+.

    Unlike a config snapshot this reads every file under the captured roots, so
    it is the one capture that can put a host's secrets into the store on an
    operator's behalf. Hosts cannot be reached inbound, so the Controller parks
    the request and hands it over on the host's next check-in.
    """
    who = _require_writer(request)
    ok, message = controller.request_restore_point(who, host_id)
    if not ok:
        raise HTTPException(status_code=502, detail=message)
    store.log_audit(who.user, "request-restore-point", host_id)
    return {"requested": True, "message": message}


@app.get("/api/restore-points")
def api_restore_points(request: Request, host_id: str = Query(default=""),
                       restorable: bool = Query(default=False)) -> dict:
    """What this host can be put back to. `restorable` hides captures still in
    progress — an open point is not a machine you can return to."""
    _require_identity(request)
    return {"points": store.list_restore_points(host_id, sealed_only=restorable)}


@app.get("/api/restore-points/{point_id}")
def api_restore_point(point_id: int, request: Request) -> dict:
    _require_identity(request)
    p = store.restore_point(point_id)
    if not p:
        raise HTTPException(status_code=404, detail="No such restore point.")
    ents = store.restore_point_entries(point_id)
    p["files"] = len(ents)
    p["bytes"] = sum(int(e["size"] or 0) for e in ents)
    # What it holds per captured root. The console shows only the first page of
    # the manifest, so a breakdown computed there would understate every root
    # after the first.
    p["by_root"] = store.restore_point_roots(point_id)
    return p


@app.get("/api/restore-points/{point_id}/manifest")
def api_restore_point_manifest(point_id: int, request: Request,
                               limit: int = Query(default=2000, le=20000),
                               offset: int = Query(default=0)) -> dict:
    """Paged, for the same reason the capture is chunked."""
    _require_identity(request)
    if not store.restore_point(point_id):
        raise HTTPException(status_code=404, detail="No such restore point.")
    return {"entries": store.restore_point_entries(point_id, limit=limit,
                                                   offset=offset),
            "limit": limit, "offset": offset}


@app.delete("/api/restore-points/{point_id}")
def api_delete_restore_point(point_id: int, request: Request) -> dict:
    who = _require_writer(request)
    p = store.restore_point(point_id)
    if not p:
        raise HTTPException(status_code=404, detail="No such restore point.")
    store.delete_restore_point(point_id)
    store.log_audit(who.user, "restore-point.delete",
                    f"{p['host_id']} {p.get('label') or point_id}")
    return {"ok": True}


@app.post("/api/restore-points/{point_id}/restore")
def api_restore_point_restore(point_id: int, request: Request,
                              body: dict = Body(default=None)) -> dict:
    """Put this host back to this point, then reboot it.

    OPERATOR+. The single most consequential thing this service can be asked
    for: it rewrites a filesystem as root and restarts the machine. The host
    is taken from the POINT, never from the request — a caller cannot name a
    host, so no request can ask web-01 to become web-02.
    """
    who = _require_writer(request)
    p = store.restore_point(point_id)
    if not p:
        raise HTTPException(status_code=404, detail="No such restore point.")
    reboot = True
    if body and "reboot" in body:
        reboot = bool(body.get("reboot"))
    try:
        job = store.queue_point_restore(p["host_id"], point_id, who.user,
                                        reboot=reboot)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {"job": job, "detail": (
        f"{p['host_id']} will be put back to “{p.get('label') or point_id}” on its "
        f"next check-in" + (" and then reboot." if reboot else "."))}


@app.get("/api/restore-jobs")
def api_restore_jobs(request: Request, host_id: str = Query(default="")) -> dict:
    _require_identity(request)
    return {"jobs": store.restore_jobs(host_id)}


@app.get("/api/agent/restore-point/pending")
def agent_rp_pending(request: Request, host_id: str = Query(...)) -> dict:
    """What this host should be putting itself back to, if anything.

    The manifest is NOT inlined — it is a whole filesystem. The agent pages it
    from /api/agent/restore-point/manifest and fetches blobs it does not
    already have on disk.
    """
    _require_agent(request)
    job = store.pending_point_restore(host_id)
    return {"job": job}


@app.post("/api/agent/restore-point/start")
def agent_rp_start(request: Request, body: dict = Body(...)) -> dict:
    _require_agent(request)
    return {"ok": store.start_point_restore(int((body or {}).get("job_id") or 0))}


@app.get("/api/agent/restore-point/manifest")
def agent_rp_fetch_manifest(request: Request, point_id: int = Query(...),
                            limit: int = Query(default=2000, le=20000),
                            offset: int = Query(default=0)) -> dict:
    _require_agent(request)
    return {"entries": store.restore_point_entries(point_id, limit=limit,
                                                   offset=offset)}


@app.get("/api/agent/restore-point/blob")
def agent_rp_blob(request: Request, sha256: str = Query(...)) -> Response:
    """One blob, raw. The agent verifies the digest again before it writes —
    this store is content-addressed and the hash is the whole contract."""
    _require_agent(request)
    content = store.get_blob(sha256)
    if content is None:
        raise HTTPException(status_code=404, detail="No such content.")
    return Response(content=content, media_type="application/octet-stream",
                    headers={"X-Flashback-Sha256": sha256})


@app.post("/api/agent/restore-point/finish")
def agent_rp_finish(request: Request, body: dict = Body(...)) -> dict:
    _require_agent(request)
    b = body or {}
    return {"ok": store.finish_point_restore(int(b.get("job_id") or 0),
                                             ok=bool(b.get("ok", True)),
                                             note=str(b.get("note") or ""))}


@app.get("/api/agent/restores")
def agent_restores(request: Request, host_id: str = Query(...)) -> list:
    _require_agent(request)
    return store.pending_restores(host_id)


def _mode_header(meta: dict) -> dict:
    """{"X-Flashback-Mode": "0644"} when a mode was recorded, else {}.

    FOUR OCTAL DIGITS WITH A LEADING ZERO, so the other end cannot read it as
    decimal: "420" is a plausible decimal spelling of 0o644 and would be a
    silently wrong mode on a file the agent is recreating.

    ABSENT, not "0000", when nothing was recorded. The agent has to tell "the
    snapshot says 0" apart from "the snapshot does not say", because only the
    second may fall back to a safe default -- and an older Flashback that sends
    no header at all must look identical to a newer one that has nothing to say.
    """
    try:
        mode = int(meta.get("mode") or 0) & 0o7777
    except (TypeError, ValueError):
        return {}
    return {"X-Flashback-Mode": "%04o" % mode} if mode else {}


@app.get("/api/agent/restores/{restore_id}/payload")
def agent_restore_payload(request: Request, restore_id: int, host_id: str = Query(...)):
    _require_agent(request)
    payload = store.restore_payload(host_id, restore_id)
    if payload is None:
        raise HTTPException(status_code=404, detail="No such pending restore.")
    meta, content = payload
    return Response(
        content=content,
        media_type="application/octet-stream",
        headers={
            # ONE name, and it is the original one. During the two days this
            # product was called Baseline it sent X-Baseline-* as well; every
            # agent build in existence reads X-Flashback-* — the older ones as
            # their only name, the rename-era ones as their fallback — so this
            # single header reaches all of them. Re-adding X-Baseline-* now
            # would put the config manager's name on the backup tool's wire.
            "X-Flashback-Path": meta["path"],
            "X-Flashback-Sha256": meta["sha256"],
            "Content-Disposition": 'attachment; filename="restore.bin"',
            **_mode_header(meta),
        },
    )


@app.post("/api/agent/restores/{restore_id}/ack")
def agent_restore_ack(request: Request, restore_id: int, host_id: str = Query(...),
                      body: dict = Body(default=None)) -> dict:
    _require_agent(request)
    ok = True
    if isinstance(body, dict) and "ok" in body:
        ok = bool(body["ok"])
    if not store.ack_restore(host_id, restore_id, ok):
        raise HTTPException(status_code=404, detail="No such pending restore.")
    return {"id": restore_id, "status": "applied" if ok else "failed"}


# A tiny plain-text health alias some probes prefer.
@app.get("/healthz", response_class=PlainTextResponse)
def healthz() -> str:
    return "ok"
