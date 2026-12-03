"""A forged Baseline superuser can declare a state that runs as root on the fleet.

So Baseline authenticates the gateway with SYSIBLE_BASELINE_GATEWAY_SECRET, held
only by the gateway and this service. Every service on the network carries
SYSIBLE_SSO_SHARED_SECRET; if that were Baseline's credential too, then reading
it out of your own environment and stamping `X-Sysible-Role: superuser` would be
the whole attack. gateway/Caddyfile names this service as the reason the split
exists.

There is a documented FALLBACK for installs predating the split: with
SYSIBLE_BASELINE_GATEWAY_SECRET unset, the platform-wide secret is accepted. It
is the right call -- an upgrade must not brick the console -- and it is announced
at startup.

ON STDOUT. Which nobody reads. The blast radius here is the FLEET, wider than the
updater's single host, and the operator could not see it from the console that
exists to tell them about their platform.

Baseline also had no /api/whoami, which both Flashback and the Visualizer have,
so the posture had nowhere to go. It has one now, and it is AUTHENTICATED on
purpose: /api/health is public, and "this deployment shares the platform-wide
secret" is exactly the sentence an attacker would like to read first.
"""
import importlib
import os
import sys

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

OWN_SECRET = "b" * 32
SHARED = "s" * 32
TOKEN = "t" * 64


# The environment entries `_client` rewrites, and the modules that read them.
# Reload order matters: env feeds identity, and identity and store feed app.
_TOUCHED = (
    "SYSIBLE_BASELINE_TRUST_GATEWAY_AUTH",
    "SYSIBLE_SSO_SHARED_SECRET",
    "SYSIBLE_BASELINE_AGENT_TOKEN",
    "SYSIBLE_BASELINE_DATA",
    "SYSIBLE_BASELINE_GATEWAY_SECRET",
    "SYSIBLE_BASELINE_DB",
)
_RELOAD = ("backend.env", "backend.identity", "backend.store", "backend.app")


@pytest.fixture(autouse=True)
def _leave_the_suite_as_we_found_it():
    """Put the process environment AND sys.modules back after every test here.

    `_client` below rewrites real os.environ entries and reloads Baseline under
    them, because the secret under test is read once at import time. Both
    outlive the test, and this file sorts immediately before
    test_an_environment_change_is_followed.py, which stands up a real server
    with import_module -- that hands back whatever is already cached. So that
    test got a Baseline holding THIS file's secrets and refused its own header
    with a 401. It passed alone and failed in the suite, which is the worst way
    to find out, and the reason the restore is here rather than in each test.

    Restoring the environment alone would not be enough: the modules have
    already read it. They are reloaded under the restored environment so the
    next importer gets the real one. Reload is side-effect-free here -- these
    modules only recompute paths and settings at import.
    """
    keep = {k: os.environ.get(k) for k in _TOUCHED}
    try:
        yield
    finally:
        for k, v in keep.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        for mod in _RELOAD:
            if mod in sys.modules:
                try:
                    importlib.reload(sys.modules[mod])
                except Exception:
                    # Never let a teardown reload mask the test's own result;
                    # dropping it forces a clean import for whoever is next.
                    sys.modules.pop(mod, None)


def _client(tmp_path, own_secret):
    """A Baseline with, or without, its own gateway secret."""
    from starlette.testclient import TestClient
    os.environ.update(
        SYSIBLE_BASELINE_TRUST_GATEWAY_AUTH="1",
        SYSIBLE_SSO_SHARED_SECRET=SHARED,
        SYSIBLE_BASELINE_AGENT_TOKEN=TOKEN,
        SYSIBLE_BASELINE_DATA=str(tmp_path),
    )
    if own_secret is None:
        os.environ.pop("SYSIBLE_BASELINE_GATEWAY_SECRET", None)
    else:
        os.environ["SYSIBLE_BASELINE_GATEWAY_SECRET"] = own_secret
    os.environ.pop("SYSIBLE_BASELINE_DB", None)
    for mod in ("backend.env", "backend.identity", "backend.store", "backend.app"):
        if mod in sys.modules:
            importlib.reload(sys.modules[mod])
    import backend.app as m
    m = importlib.reload(m)
    m.store.init_db()
    return TestClient(m.app, base_url="http://slop.lan")


def _hdrs(secret, role="operator"):
    return {"x-sysible-user": "alice", "x-sysible-role": role,
            "x-sysible-auth": secret}


class TestTheFallbackIsReported:
    def test_whoami_says_so_when_the_platform_wide_secret_is_in_use(self, tmp_path):
        with _client(tmp_path, None) as c:
            r = c.get("/api/whoami", headers=_hdrs(SHARED))
            assert r.status_code == 200, r.text
            assert r.json()["shared_secret_fallback"] is True, \
                "an operator cannot act on a warning that only exists in a log"

    def test_whoami_says_so_when_it_has_its_own_secret(self, tmp_path):
        with _client(tmp_path, OWN_SECRET) as c:
            r = c.get("/api/whoami", headers=_hdrs(OWN_SECRET))
            assert r.status_code == 200, r.text
            assert r.json()["shared_secret_fallback"] is False, \
                "a healthy install must not show a warning it has already fixed"

    def test_whoami_carries_the_identity_like_its_siblings(self, tmp_path):
        """Flashback and the Visualizer both return user/role here; the console
        reads the same shape from all three."""
        with _client(tmp_path, OWN_SECRET) as c:
            body = c.get("/api/whoami", headers=_hdrs(OWN_SECRET)).json()
        assert body["user"] == "alice"
        assert body["role"] == "operator"
        assert body["can_write"] is True
        assert body["gateway_configured"] is True

    def test_an_auditor_may_read_its_own_posture(self, tmp_path):
        """A read-only role gets a read-only console; it must not be the one
        role that cannot see why the console is warning it."""
        with _client(tmp_path, OWN_SECRET) as c:
            r = c.get("/api/whoami", headers=_hdrs(OWN_SECRET, role="auditor"))
            assert r.status_code == 200, r.text
            assert r.json()["can_write"] is False


class TestItDoesNotLeakToAnUnauthenticatedCaller:
    def test_whoami_needs_an_identity(self, tmp_path):
        with _client(tmp_path, None) as c:
            assert c.get("/api/whoami").status_code == 401

    def test_a_wrong_secret_is_refused(self, tmp_path):
        with _client(tmp_path, OWN_SECRET) as c:
            r = c.get("/api/whoami", headers=_hdrs("wrong" * 8))
            assert r.status_code == 401, r.text

    def test_the_public_health_route_says_nothing_about_secrets(self, tmp_path):
        """/api/health is unauthenticated. "This deployment shares the
        platform-wide secret" is the first thing an attacker would want."""
        with _client(tmp_path, None) as c:
            body = c.get("/api/health").json()
        assert "shared_secret_fallback" not in body, body
        assert not any("secret" in k.lower() for k in body), body


class TestTheSeparationItselfStillHolds:
    """The reporting is worth nothing if the split stops working."""

    def test_the_platform_wide_secret_is_refused_once_it_has_its_own(self, tmp_path):
        with _client(tmp_path, OWN_SECRET) as c:
            r = c.get("/api/states", headers=_hdrs(SHARED))
            assert r.status_code == 401, \
                "the platform-wide secret still forges a Baseline identity"

    def test_an_auditor_cannot_write_a_state(self, tmp_path):
        with _client(tmp_path, OWN_SECRET) as c:
            r = c.post("/api/states/anything", headers=_hdrs(OWN_SECRET, role="auditor"),
                       json={"sls": "x: y\n"})
            assert r.status_code == 403, r.text
