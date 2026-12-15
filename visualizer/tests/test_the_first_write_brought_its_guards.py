"""Visualizer writes now. These are the guards its read-only contract demanded.

test_the_visualizer_only_reads.py held this line:

    "A component that only reads needs no write guard, no CSRF token and no role
     floor beyond 'signed in' — and every one of those absences stops being
     correct the moment somebody adds the first mutating route. The failure
     would be silent: the route would work, and the three defences it needed
     would simply not be there, because nothing in the file ever said they
     were required."

Stored diagrams are that first mutating route, so that test is retired and this
one takes its place. It is NOT a list of routes to keep updated by hand -- that
is the same silent failure one level up. It ENUMERATES the app's own routing
table, finds every POST/PUT/PATCH/DELETE, and drives each one as an auditor and
as an anonymous caller. A new mutating route that forgets its guard fails here
on the day it is written, without anyone adding it to a list.

The three defences, and where each one is:

  * ROLE FLOOR -- app._require_writer, which is identity.Identity.can_write:
    superuser or operator. Auditors read.
  * WRITE GUARD -- the same call, on every mutating route. That is what the
    enumeration below checks.
  * CSRF -- these are JSON endpoints. A cross-origin form POST cannot send
    application/json, and a fetch() that can triggers a preflight the gateway
    does not answer. Flashback answers the same question the same way behind
    the same gateway; the test below pins the content type so that argument
    stays true.

Run: pytest visualizer/tests/
"""
import importlib
import os
import sys

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

MUTATING = {"POST", "PUT", "PATCH", "DELETE"}


def _load(tmp_path, role="operator", gateway=False):
    os.environ.update(
        SYSIBLE_VISUALIZER_DATA_DIR=str(tmp_path),
        SYSIBLE_VISUALIZER_DB_PATH=str(tmp_path / "diagrams.db"),
        SYSIBLE_VISUALIZER_LOCAL_ROLE=role,
        SYSIBLE_VISUALIZER_TRUST_GATEWAY_AUTH="1" if gateway else "0",
    )
    if gateway:
        os.environ["SYSIBLE_SSO_SHARED_SECRET"] = "test-secret"
    else:
        os.environ.pop("SYSIBLE_SSO_SHARED_SECRET", None)
    for m in ("backend.identity", "backend.diagrams", "backend.app"):
        if m in sys.modules:
            importlib.reload(sys.modules[m])
    import backend.identity  # noqa: F401
    import backend.diagrams  # noqa: F401
    import backend.app as appmod
    return importlib.reload(appmod)


def _client(mod):
    from starlette.testclient import TestClient
    return TestClient(mod.app)


def _mutating_routes(mod):
    """Every state-changing route the app actually declares, with a usable path."""
    out = []
    for r in mod.app.routes:
        methods = (getattr(r, "methods", None) or set()) & MUTATING
        if not methods:
            continue
        for m in sorted(methods):
            out.append((m, r.path.replace("{diagram_id}", "1")))
    return out


@pytest.fixture()
def operator(tmp_path):
    mod = _load(tmp_path, role="operator")
    with _client(mod) as c:
        yield c, mod


@pytest.fixture()
def auditor(tmp_path):
    mod = _load(tmp_path, role="auditor")
    with _client(mod) as c:
        yield c, mod


# ------------------------------------------------- there ARE mutating routes

def test_the_app_has_mutating_routes_now(operator):
    """If this ever goes back to zero, the retired read-only test was the right
    one and this file should go back to being it."""
    c, mod = operator
    assert _mutating_routes(mod), (
        "no mutating routes found — did the diagram store get removed?")


# ----------------------------------------------------------- the role floor

def test_every_mutating_route_refuses_an_auditor(auditor):
    """The guard, checked by driving the routing table rather than a hand-kept
    list. A new write route that forgets _require_writer fails here."""
    c, mod = auditor
    checked = 0
    for method, path in _mutating_routes(mod):
        r = c.request(method, path, json={"name": "x"})
        assert r.status_code == 403, (
            f"{method} {path} answered {r.status_code} to an auditor; "
            "every mutating route must go through _require_writer")
        checked += 1
    assert checked, "nothing was checked"


def test_an_auditor_is_told_what_to_ask_for(auditor):
    c, mod = auditor
    body = c.post("/api/diagrams", json={"name": "x"}).json()["detail"]
    assert "operator" in body.lower(), body
    assert "Access" in body, "the refusal does not say where the grant comes from"


def test_an_operator_may_write(operator):
    c, mod = operator
    assert c.post("/api/diagrams", json={"name": "Edge"}).status_code == 201


def test_can_write_is_the_single_source_of_the_floor(tmp_path):
    """The floor is identity.can_write, not a second copy of the role list."""
    mod = _load(tmp_path, role="auditor")
    import backend.identity as ident
    assert ident.Identity("x", "auditor").can_write is False
    assert ident.Identity("x", "operator").can_write is True
    assert ident.Identity("x", "superuser").can_write is True
    assert ident.Identity("x", "nonsense").can_write is False, "unknown roles must fail closed"


# -------------------------------------------------------- unauthenticated

def test_every_mutating_route_refuses_a_caller_with_no_identity(tmp_path):
    """Gateway mode with no proof header: identity.current() returns None, so
    the guard must refuse before it ever reaches can_write."""
    mod = _load(tmp_path, role="operator", gateway=True)
    with _client(mod) as c:
        for method, path in _mutating_routes(mod):
            r = c.request(method, path, json={"name": "x"})
            assert r.status_code == 401, (
                f"{method} {path} answered {r.status_code} to a caller with no "
                "gateway proof")


def test_a_forged_role_header_without_the_secret_is_refused(tmp_path):
    """The trust boundary, on the write half. Stamping the headers is not
    enough — the shared-secret proof is what the gateway has and a browser
    does not."""
    mod = _load(tmp_path, role="operator", gateway=True)
    with _client(mod) as c:
        r = c.post("/api/diagrams", json={"name": "x"},
                   headers={"X-Sysible-User": "mallory", "X-Sysible-Role": "superuser"})
        assert r.status_code == 401, r.status_code


# ---------------------------------------------------------------- reading

def test_an_auditor_may_still_read_diagrams(auditor):
    """Looking at a drawing is reading. The floor is on the writes only."""
    c, mod = auditor
    r = c.get("/api/diagrams")
    assert r.status_code == 200, r.status_code
    assert r.json()["can_write"] is False, (
        "the console would offer an auditor edit controls that then 403")


def test_the_read_routes_did_not_acquire_a_floor(operator, tmp_path):
    c, mod = operator
    for path in ("/api/health", "/api/whoami", "/api/apps", "/api/diagrams"):
        assert c.get(path).status_code == 200, path


# -------------------------------------------------------------------- CSRF

def test_the_write_routes_take_json_not_form_posts(operator):
    """The cross-origin argument in one assertion.

    A <form> can only send urlencoded/multipart/plain bodies, and none of them
    parses here — so a page on another origin cannot drive these routes by
    submitting a form at them, which is the attack CSRF tokens exist for.
    """
    c, mod = operator
    r = c.post("/api/diagrams", data={"name": "from a form"})
    assert r.status_code == 422, (
        f"a form-encoded body was accepted ({r.status_code}); the CSRF argument "
        "in diagrams.py depends on it not being")
