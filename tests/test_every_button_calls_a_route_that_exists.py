"""Every path a front end asks for must be a path its server serves.

"Test every button, api, every url."

A button that calls a URL nobody serves fails only when somebody presses it,
and it fails as a 404 that the view blames on something else. That is not
hypothetical: the Host Enrollment screen's "Use the server's hosts file"
button called /api/names/server-hosts, the Controller BFF had no such route,
and the SPA catch-all answers any unknown api/ path with a flat 404 -- so the
operator was told the Controller "cannot read /etc/hosts" and advised to mount
/etc into the container, which would not have helped, because the file was
never asked for.

Both sides' tests passed the whole time. The backend's asserted its route
existed (/remote/names/server-hosts, and a test still asserts it). The
frontend's asserted the button called the client method. Nothing checked that
the path the client asks for is a path the server it talks to actually has.

THREE THINGS THIS HAD TO LEARN, each found by the census reporting nonsense:

  * The apps disagree about /api. SLEP's backend declares "/version" and is
    mounted under /api; Connect's declares "/api/version" outright. Comparing
    raw paths reported 53 of 53 SLEP calls broken. Both sides are normalised.

  * The Controller's front end does not call api('path') at all -- it uses a
    typed client (api.alertsGet()), so its paths live in api.js.

  * The Controller front end talks to its BFF, not to the controller backend.
    Compared against the backend it looked like 50 of 76 calls were dead; the
    BFF is the thing on the other end of the fetch.

A census that reports almost everything broken is a broken census, and each of
those read exactly like a catastrophic finding until it was checked.
"""
import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]

# app -> (frontend source dir, the dir holding the routes IT talks to)
# The Controller's front end talks to its BFF (apps/controller/webgui), not to
# apps/controller/backend, which is a separate hop the BFF makes on its behalf.
APPS = {
    "slep":       ("apps/slep/webgui/frontend/src",       "apps/slep/backend"),
    "connect":    ("apps/connect/webgui/frontend/src",    "apps/connect/backend"),
    "controller": ("apps/controller/webgui/frontend/src", "apps/controller/webgui"),
}

ROUTE_RE = re.compile(
    r"""@[a-z_]+\.(?:get|post|put|delete|patch|websocket)\(\s*['"]([^'"]+)""")
CALL_RE = re.compile(r"""api\(\s*['"`]([A-Za-z0-9/_\-.]+)""")
CLIENT_RE = re.compile(r"""["'`](/[A-Za-z0-9/_\-.${}]*)["'`]""")


def _norm(p):
    """One spelling for both conventions: with and without the /api mount."""
    p = "/" + p.lstrip("/")
    if p == "/api" or p.startswith("/api/"):
        p = p[4:] or "/"
    return p


def _calls(app):
    """{normalised path: is_prefix}. is_prefix means the literal was the start
    of a concatenated or templated URL (`api('hosts/' + id)`), so the rest is
    built at run time and only the prefix can be checked."""
    fe = ROOT / APPS[app][0]
    out = {}
    if app == "controller":
        # a typed client: every URL it will ever request is in this one file
        for m in CLIENT_RE.finditer((fe / "api.js").read_text(errors="ignore")):
            lit = m.group(1)
            if "${" in lit:
                out[_norm(lit.split("${")[0])] = True
            else:
                out[_norm(lit)] = lit.endswith("/")
        return out
    for f in fe.rglob("*.js*"):
        for m in CALL_RE.finditer(f.read_text(errors="ignore")):
            lit = m.group(1)
            out[_norm(lit)] = lit.endswith("/")
    return out


def _routes(app):
    out = set()
    for f in (ROOT / APPS[app][1]).rglob("*.py"):
        for m in ROUTE_RE.finditer(f.read_text(errors="ignore")):
            out.add(_norm(m.group(1)))
    return out


def _served(call, is_prefix, routes):
    c = call.rstrip("/") or "/"
    for r in routes:
        rr = r.rstrip("/") or "/"
        if c == rr:
            return True
        if "{" in rr and re.match(
                "^" + re.sub(r"\\\{[^}]*\\\}", r"[^/]+", re.escape(rr)) + "$", c):
            return True
        if is_prefix and rr.startswith(c + "/"):
            return True
    return False


@pytest.mark.parametrize("app", sorted(APPS))
def test_the_census_found_something(app):
    """A guard on the guard. Every wrong version of this file produced either
    nothing or everything; a parse that finds no calls would make the real
    assertion below pass silently forever."""
    calls, routes = _calls(app), _routes(app)
    assert len(calls) >= 5, f"{app}: only {len(calls)} front-end paths — the parse is broken"
    assert len(routes) >= 5, f"{app}: only {len(routes)} routes — the parse is broken"


@pytest.mark.parametrize("app", sorted(APPS))
def test_every_path_the_front_end_asks_for_is_served(app):
    routes = _routes(app)
    dead = sorted(c for c, pref in _calls(app).items() if not _served(c, pref, routes))
    assert not dead, (
        "%s's front end calls paths its server does not serve, so the buttons "
        "behind them 404: %s" % (app, dead)
    )
