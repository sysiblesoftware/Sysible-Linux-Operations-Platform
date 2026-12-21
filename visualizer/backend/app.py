"""Sysible Visualizer — the SLOP activity & log console.

One place to read what happened across the whole platform, SEPARATED BY APP:
Controller, SLEP, Connect and Flashback each get their own panel, fed by that
app's own activity/audit API. Everything it SHOWS is read-only: Visualizer stores
none of it and mutates nothing upstream, forwarding the caller's own SSO identity
so each app applies its own role rules to the real human behind the request (see
sources.py for the trust argument).

It does own one thing. Hand-drawn architecture diagrams have no upstream to be
fetched from — the firewall, the ISP and the boxes somebody drew around them
exist nowhere in the fleet — so those are stored here, and those routes are the
only ones that write. See diagrams.py for why that was worth ending the
read-only contract for, and what had to come with it.

Endpoints
    GET  /                      the console (server-rendered UI)
    GET  /api/health            liveness for the portal dot
    GET  /api/whoami            the caller's identity/role
    GET  /api/apps              the app list + which are reachable
    GET  /api/activity?app=&limit=   one app's normalised events
    GET  /api/logs              this console's own service log
    GET  /api/log-sources       every log the Logs view can read
    GET  /api/log?app=&ref=     a raw log body (run log, service log, or ring)
    GET  /api/diagrams          stored architecture diagrams (any signed-in role)
    POST /api/diagrams          create one                        (operator+)
    GET  /api/diagrams/{id}     one diagram with its document
    PUT  /api/diagrams/{id}     overwrite one                     (operator+)
    POST /api/diagrams/{id}/rename                                (operator+)
    DELETE /api/diagrams/{id}                                     (operator+)
"""
from __future__ import annotations

import logging
import os

from fastapi import Body, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from . import applog, diagrams, identity, sources, ui

# THE RING GOES UP AT IMPORT, not at startup: uvicorn logs its own startup, and
# a ring attached afterwards would miss the one stretch of log an operator most
# wants after a service refuses to come up. This console SHOWS other apps'
# activity; until now it kept no account of its own.
applog.install("sysible.visualizer")
_log = logging.getLogger("sysible.visualizer")

app = FastAPI(title="Sysible Visualizer", docs_url=None, redoc_url=None, openapi_url=None)

# Visualizer takes no uploads; a small cap is plenty and closes the unbounded-body
# memory DoS. Enforced against ACTUAL streamed bytes, not just Content-Length (a
# Content-Length-only check is bypassable with Transfer-Encoding: chunked).
_MAX_REQUEST_BYTES = int(os.environ.get("SYSIBLE_VISUALIZER_MAX_REQUEST_BYTES", str(1 * 1024 * 1024)))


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
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    resp.headers.setdefault("Content-Security-Policy", "frame-ancestors 'self'")
    # Everything here is another user's audit data — never let it sit in a cache.
    resp.headers.setdefault("Cache-Control", "no-store")
    if request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").split(",")[0].strip() == "https":
        resp.headers.setdefault("Strict-Transport-Security", "max-age=63072000; includeSubDomains")
    return resp


@app.on_event("startup")
def _startup() -> None:
    notice = identity.startup_notice()
    print(notice, flush=True)
    _log.info("Visualizer started \u2014 %s", " ".join(str(notice).split()))
    # The diagram store, created on first boot. Guarded: a Visualizer whose
    # volume is missing or unwritable must still serve the activity, topology
    # and log views, which need no storage at all. Losing the drawings is bad;
    # losing the console because of them would be worse, and that is exactly
    # what an unhandled error here would do -- uvicorn refuses to start.
    try:
        diagrams.init_db()
    except Exception as exc:  # noqa: BLE001
        print(f"Visualizer: diagrams are unavailable ({exc}). "
              f"Everything else still works.", flush=True)


def _wants_html(request: Request) -> bool:
    """True for a browser navigation, as opposed to the console's own fetch().
    Chooses only the ERROR REPRESENTATION — never authorization."""
    return "text/html" in (request.headers.get("accept") or "")


@app.exception_handler(HTTPException)
async def _http_error(request: Request, exc: HTTPException):
    """Refuse in the representation the caller can actually read: a navigation gets
    the diagnostic page naming the wiring fault, fetch()/API callers keep JSON."""
    if exc.status_code in (401, 403) and _wants_html(request):
        code, why = identity.deny_reason(request)
        if not why:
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
    """Signed in AND allowed to change something.

    The role floor for every route that writes a diagram. Reading one is still
    open to an auditor -- looking at a drawing is reading -- so this guards the
    mutating half only, exactly as Flashback does behind the same gateway.

    Failing closed is the point: identity.current() returns None for a request
    that did not come through the gateway, and can_write is False for any role
    this module does not recognise, so a missing header is a refusal rather than
    a default.
    """
    who = _require_identity(request)
    if not who.can_write:
        raise HTTPException(
            status_code=403,
            detail=(f"{who.user} is an auditor here, and diagrams are editable by "
                    "operators and admins. Ask for an operator grant on Visualizer "
                    "in SLOP Administration -> Access."))
    return who


@app.get("/", response_class=HTMLResponse)
def console(request: Request):
    who = _require_identity(request)
    return HTMLResponse(ui.page(who.user, who.role))


@app.get("/favicon.svg", include_in_schema=False)
def favicon() -> Response:
    """The tab icon. Public and unauthenticated on purpose: the browser fetches it
    for the REFUSAL page too, which is served to callers who have no identity yet
    — and an icon is not a secret. The pages reference it RELATIVELY, so it
    resolves under whatever prefix the gateway serves this app at
    (/visualizer/favicon.svg) and standalone at the root alike."""
    return Response(
        content=ui.FAVICON_SVG,
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/api/health")
def health() -> dict:
    return {"status": "ok", "service": "visualizer"}


@app.get("/api/whoami")
def whoami(request: Request) -> dict:
    who = _require_identity(request)
    return {"user": who.user, "role": who.role}


@app.get("/api/apps")
def api_apps(request: Request) -> dict:
    _require_identity(request)
    # `log` so the console can offer the Log button only where there is one to
    # fetch. It used to be shown for every app and failed on the three that
    # expose none — the button and the refusal are the same list now.
    return {"apps": [{"key": k, "label": sources.APPS[k][0], "log": sources.has_log(k)}
                     for k in sources.app_keys()]}


@app.get("/api/logs")
def api_logs(request: Request, lines: int = Query(400, ge=1, le=5000)) -> dict:
    """This console's OWN log.

    Asked for as "There are no live logs that I have in the other apps". The
    Visualizer shows every other app's activity and kept no account of its own,
    so when a source came back empty there was no way to tell "that app had
    nothing to report" from "we could not reach it".

    Any signed-in identity, like everything else here: this console is read-only
    oversight. The ring redacts the gateway secret before anything is kept.
    """
    _require_identity(request)
    return {"log": applog.tail(lines), **applog.stats()}


@app.get("/api/activity")
def api_activity(request: Request, app: str = Query(...),
                 limit: int = Query(100, ge=1, le=sources.MAX_LIMIT)) -> dict:
    who = _require_identity(request)
    try:
        return sources.fetch(app, who, limit)
    except KeyError:
        raise HTTPException(status_code=404, detail="Unknown app.")


@app.get("/api/topology")
def api_topology(request: Request, posture: int = Query(0, ge=0, le=1)) -> dict:
    """The fleet map. ?posture=1 adds the expensive whole-fleet posture sweep
    (critical rings + gateway labels); the console requests the map without it
    first so the graph paints immediately, then overlays."""
    who = _require_identity(request)
    return sources.topology(who, with_posture=bool(posture))


@app.get("/api/log-sources")
def api_log_sources(request: Request) -> dict:
    """What the Logs view can read, as the server sees it.

    Not the same list as /api/apps: that one is the ACTIVITY tabs, and the two
    sets differ in both directions — this console keeps a log and has no
    activity trail of its own, and an app could have a trail and no log. Served
    rather than hard-coded in the page so a source added here appears in the
    view without a second edit, which is how the Log button came to be offered
    on three apps that had none.
    """
    _require_identity(request)
    return {"sources": sources.log_sources()}


@app.get("/api/log", response_class=PlainTextResponse)
def api_log(request: Request, app: str = Query(...), ref: str = Query("")):
    who = _require_identity(request)
    # SELF_KEY is this console, which is deliberately absent from APPS: it
    # aggregates other apps' activity and has none of its own. Checking only
    # APPS made the Logs view 404 on the one log it can always reach.
    if app not in sources.APPS and app != sources.SELF_KEY:
        raise HTTPException(status_code=404, detail="Unknown app.")
    text, err = sources.fetch_log(app, who, ref)
    if err:
        raise HTTPException(status_code=502, detail=err)
    return PlainTextResponse(text or "")


# ---------------------------------------------------------------- diagrams
#
# The only writes in this service. Everything above reads from the app that owns
# the record; nothing owns a hand-drawn diagram, so these own it here.
def _diagram_or_404(diagram_id: int) -> dict:
    d = diagrams.get_diagram(diagram_id)
    if d is None:
        raise HTTPException(status_code=404, detail="No such diagram.")
    return d


def _bad(exc: diagrams.DiagramError) -> HTTPException:
    """A Conflict is 409 and everything else is 400, so a client can tell "you
    sent something wrong" from "somebody else got there first" without reading
    the sentence."""
    code = 409 if isinstance(exc, diagrams.Conflict) else 400
    return HTTPException(status_code=code, detail=str(exc))


@app.get("/api/diagrams")
def api_diagrams(request: Request) -> dict:
    who = _require_identity(request)
    return {"diagrams": diagrams.list_diagrams(), "can_write": who.can_write}


@app.get("/api/diagrams/{diagram_id}")
def api_diagram(request: Request, diagram_id: int) -> dict:
    who = _require_identity(request)
    return {"diagram": _diagram_or_404(diagram_id), "can_write": who.can_write}


@app.post("/api/diagrams", status_code=201)
def api_diagram_create(request: Request, body: dict = Body(default={})) -> dict:
    who = _require_writer(request)
    try:
        return {"diagram": diagrams.create_diagram(
            body.get("name", ""), who.user, body.get("doc"))}
    except diagrams.DiagramError as exc:
        raise _bad(exc)


@app.put("/api/diagrams/{diagram_id}")
def api_diagram_save(request: Request, diagram_id: int,
                     body: dict = Body(default={})) -> dict:
    who = _require_writer(request)
    _diagram_or_404(diagram_id)
    rev = body.get("rev")
    try:
        return {"diagram": diagrams.save_diagram(
            diagram_id, body.get("name", ""), body.get("doc"), who.user,
            int(rev) if rev is not None else None)}
    except diagrams.DiagramError as exc:
        raise _bad(exc)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="rev must be a number.")


@app.post("/api/diagrams/{diagram_id}/rename")
def api_diagram_rename(request: Request, diagram_id: int,
                       body: dict = Body(default={})) -> dict:
    who = _require_writer(request)
    _diagram_or_404(diagram_id)
    try:
        return {"diagram": diagrams.rename_diagram(diagram_id, body.get("name", ""), who.user)}
    except diagrams.DiagramError as exc:
        raise _bad(exc)


@app.delete("/api/diagrams/{diagram_id}")
def api_diagram_delete(request: Request, diagram_id: int) -> dict:
    _require_writer(request)
    if not diagrams.delete_diagram(diagram_id):
        raise HTTPException(status_code=404, detail="No such diagram.")
    return {"deleted": diagram_id}
