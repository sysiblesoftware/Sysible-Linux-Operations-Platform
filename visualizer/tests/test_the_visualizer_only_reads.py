"""The run visualizer reads. It has no route that changes anything, and that is
a property rather than an accident.

Found by the QA sweep's reachability pass, which went looking for endpoints
nothing calls and turned up /api/whoami here. In Flashback the same endpoint
was worth a consistency test, because that component HAS writes and a
diagnostic reporting `can_write` could disagree with the guard that enforces it.
Here there is nothing to disagree with: the visualizer declares no POST, PUT,
PATCH or DELETE at all.

That is the thing worth holding. A component that only reads needs no write
guard, no CSRF token and no role floor beyond "signed in" — and every one of
those absences stops being correct the moment somebody adds the first mutating
route. The failure would be silent: the route would work, and the three
defences it needed would simply not be there, because nothing in the file ever
said they were required.

So this test fails when the first one appears, and says what to do about it.
"""
import importlib
import os
import sys
import warnings

import pytest

warnings.filterwarnings("ignore")
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

SECRET = "test-shared-secret"
SIGNED = {"X-Sysible-Auth": SECRET, "X-Sysible-User": "admin",
          "X-Sysible-Role": "superuser"}
MUTATING = {"POST", "PUT", "PATCH", "DELETE"}


@pytest.fixture()
def app_mod(tmp_path):
    os.environ.update(
        SYSIBLE_VISUALIZER_TRUST_GATEWAY_AUTH="1",
        SYSIBLE_SSO_SHARED_SECRET=SECRET,
    )
    for mod in ("backend.identity", "backend.app"):
        if mod in sys.modules:
            importlib.reload(sys.modules[mod])
    import backend.app as m
    return importlib.reload(m)


@pytest.fixture()
def cl(app_mod):
    from starlette.testclient import TestClient
    with TestClient(app_mod.app, base_url="http://slop.lan") as c:
        yield c


def test_it_declares_no_route_that_changes_anything(app_mod):
    """Asked of the app's own route table, so a new route counts the moment it
    is registered."""
    mutating = sorted(
        "%s %s" % (verb, r.path)
        for r in app_mod.app.routes
        for verb in sorted(set(getattr(r, "methods", []) or []) & MUTATING))
    assert not mutating, (
        "the visualizer has grown mutating routes: %s\n\n"
        "It was read-only, so it has no write guard, no CSRF token and no role "
        "floor above 'signed in'. Each of those now has to be decided rather "
        "than inherited — see flashback's _require_writer and the IdP's "
        "_access_guard for the two shapes used elsewhere." % mutating)


def test_there_are_routes_to_have_been_checked(app_mod):
    """Guards the test above against passing because the app is empty."""
    paths = {r.path for r in app_mod.app.routes if getattr(r, "methods", None)}
    assert len(paths) >= 5, "only %d routes found: %s" % (len(paths), sorted(paths))


@pytest.mark.parametrize("user,role", [("admin", "superuser"),
                                       ("aud", "auditor"),
                                       ("ops", "operator")])
def test_whoami_reports_the_identity_the_gateway_asserted(cl, user, role):
    """The endpoint the sweep found. Nothing calls it, but an operator curls it
    to find out who this component thinks they are — so it has to be right.

    THREE identities, not one. The first version asserted `user == "admin"`
    while sending admin's own headers, so replacing the body with a hardcoded
    "admin" passed it — a test that cannot tell the answer from the question.
    """
    r = cl.get("/api/whoami", headers={"X-Sysible-Auth": SECRET,
                                       "X-Sysible-User": user,
                                       "X-Sysible-Role": role})
    assert r.status_code == 200, r.text
    assert r.json()["user"] == user, r.json()
    assert r.json()["role"] == role, r.json()


def test_whoami_refuses_a_caller_who_only_claims_an_identity(cl):
    """A diagnostic is not an exemption from the trust boundary: it REPORTS
    identity, so an unsigned caller must not be given one. Anyone can send
    X-Sysible-User; only the gateway can send a valid X-Sysible-Auth."""
    r = cl.get("/api/whoami", headers={"X-Sysible-User": "admin",
                                       "X-Sysible-Role": "superuser"})
    assert r.status_code == 401, (
        "whoami answered a caller who merely claimed to be an admin: %s" % r.text)
    assert SECRET not in r.text, "the refusal echoes the shared secret"


def test_every_read_route_needs_an_identity_too(cl):
    """The absence of writes is only safe while the reads are guarded — the run
    history names hosts, playbooks and failures."""
    unguarded = []
    for path in ("/api/whoami", "/api/apps"):
        if cl.get(path).status_code not in (401, 403):
            unguarded.append(path)
    assert not unguarded, "these answered an unauthenticated caller: %s" % unguarded
