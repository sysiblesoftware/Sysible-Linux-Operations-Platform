"""`/api/whoami` must report the identity the guards actually enforce.

Found by the QA sweep's reachability pass: /api/whoami is called by nothing —
not the console, not the gateway, not a test. Unlike the other endpoint that
turned up that way it is not dead weight, because it is a diagnostic: an
operator curls it to find out who this component thinks they are, which is the
first thing anyone wants when a console says "Read-only role" and they believe
they are an administrator.

But a diagnostic nothing exercises is a diagnostic nobody has checked, and the
specific risk is not that it fails — it is that it DISAGREES. whoami resolves
identity through `_require_identity` and then reports `can_write` from the
Identity object; the write guard resolves it again through `_require_writer`.
They are separate call sites reading the same thing, and a diagnostic that says
"can_write: true" to somebody the next request refuses is worse than no
diagnostic at all: it sends the operator to look at the gateway, or at their
own account, for a fault that is neither.

So these tests never assert whoami's answer on its own. Every one of them pairs
it with a request that is actually guarded, and requires the two to agree.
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
ADMIN = {"X-Sysible-Auth": SECRET, "X-Sysible-User": "admin", "X-Sysible-Role": "superuser"}
AUDITOR = {"X-Sysible-Auth": SECRET, "X-Sysible-User": "aud", "X-Sysible-Role": "auditor"}


@pytest.fixture()
def cl(tmp_path):
    from starlette.testclient import TestClient

    os.environ.update(
        SYSIBLE_FLASHBACK_TRUST_GATEWAY_AUTH="1",
        SYSIBLE_SSO_SHARED_SECRET=SECRET,
        SYSIBLE_FLASHBACK_DATA=str(tmp_path),
    )
    for mod in ("backend.identity", "backend.store", "backend.app"):
        if mod in sys.modules:
            importlib.reload(sys.modules[mod])
    import backend.app as m
    m = importlib.reload(m)
    with TestClient(m.app, base_url="http://slop.lan") as c:
        yield c


def _a_write(cl, headers):
    """A genuinely write-guarded request, so the comparison is with the real
    enforcement rather than with another copy of the same read.

    DELETE /api/restore-points/{id} is guarded by _require_writer. The point id
    does not exist, which is the point: the role check has to run BEFORE the
    lookup, or a reader learns which ids exist by the difference between 403 and
    404. That ordering is asserted below rather than assumed.
    """
    return cl.delete("/api/restore-points/999999", headers=headers)


def test_it_answers_at_all(cl):
    """Guards the rest: an endpoint nothing calls can rot without anyone
    noticing, and every assertion below would pass vacuously on a 404."""
    r = cl.get("/api/whoami", headers=ADMIN)
    assert r.status_code == 200, r.text
    assert set(r.json()) >= {"user", "role", "can_write"}, r.json()


def test_it_reports_the_user_the_gateway_asserted(cl):
    assert cl.get("/api/whoami", headers=ADMIN).json()["user"] == "admin"
    assert cl.get("/api/whoami", headers=AUDITOR).json()["user"] == "aud"


def test_it_refuses_an_unauthenticated_caller_like_everything_else(cl):
    """A diagnostic is not an exemption: it reports identity, so an unsigned
    caller must not get one. Claiming a header without the secret is the exact
    case the trust boundary exists for."""
    r = cl.get("/api/whoami", headers={"X-Sysible-User": "admin",
                                       "X-Sysible-Role": "superuser"})
    assert r.status_code == 401, (
        "whoami answered a caller who only CLAIMED an identity: %s" % r.text)
    assert SECRET not in r.text, "the refusal echoes the shared secret"


def test_can_write_true_means_a_write_is_actually_allowed(cl):
    """The agreement, in the permissive direction."""
    assert cl.get("/api/whoami", headers=ADMIN).json()["can_write"] is True
    assert _a_write(cl, ADMIN).status_code != 403, (
        "whoami says this caller can write and the write guard refuses them")


def test_can_write_false_means_a_write_is_actually_refused(cl):
    """And in the restrictive direction, which is the one that misleads: an
    auditor told they can write goes looking for a broken button."""
    assert cl.get("/api/whoami", headers=AUDITOR).json()["can_write"] is False
    assert _a_write(cl, AUDITOR).status_code == 403, (
        "whoami says this caller cannot write and the write guard allows them")


def test_an_unrecognised_role_is_not_quietly_promoted(cl):
    """Fail closed. A role the component does not know must not read as a
    writer in the diagnostic any more than it does at the guard."""
    odd = {**ADMIN, "X-Sysible-Role": "wizard"}
    r = cl.get("/api/whoami", headers=odd)
    if r.status_code == 200:
        assert r.json()["can_write"] is False, (
            "an unknown role reads as a writer in whoami")
        assert _a_write(cl, odd).status_code == 403


def test_the_role_check_runs_before_the_lookup(cl):
    """Not strictly about whoami, but it is what makes the probe above sound,
    and it is a property worth holding on its own: a reader must get 403 for an
    id that does not exist, not 404. If the lookup ran first, the difference
    between the two answers would tell an auditor which restore points exist —
    a quiet enumeration oracle in the one component whose whole job is holding
    copies of other people's configuration."""
    missing = "999999"
    assert cl.delete("/api/restore-points/" + missing,
                     headers=AUDITOR).status_code == 403, (
        "a reader learns a restore point does not exist before being refused")
    # And an admin, who IS allowed, gets the honest 404 for the same id.
    assert cl.delete("/api/restore-points/" + missing,
                     headers=ADMIN).status_code == 404
