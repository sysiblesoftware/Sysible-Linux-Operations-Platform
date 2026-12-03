"""The updater holds the host's Docker socket. Who may call it matters most here.

It authenticates with SYSIBLE_UPDATER_SECRET, known only to the IdP and itself,
precisely so that a flaw in any OTHER service on the network is not one hop from
root: every service carries SYSIBLE_SSO_SHARED_SECRET, and if that were the
updater's credential too, reading it out of your own environment and POSTing here
would be the whole attack.

There is a documented FALLBACK for installs that predate that split: with
SYSIBLE_UPDATER_SECRET unset, the platform-wide secret is accepted. It is the
right call -- bricking the update button on an upgrade would be worse -- and it
is announced on every start.

ON STDOUT. Which nobody reads. This is the one warning on the platform whose
consequence is root on the host, and the operator could not see it from the
console that is supposed to tell them about their platform.

The chain was real and both ends were open at once: backend/terminals.py in
Sysible Connect handed its whole environment, that secret included, to any
operator who opened a browser terminal. So on a legacy install:

    operator -> container shell -> `env` -> SYSIBLE_SSO_SHARED_SECRET
             -> POST /api/update-all with X-Sysible-Role: superuser
             -> Docker socket -> root on the host.

The terminal leak is fixed. This is the other end: an operator cannot act on a
warning that only exists in a log, so /api/status reports it and Administration
can show it.
"""
import importlib

import pytest
from fastapi.testclient import TestClient

SECRET = "updater-only-secret"
SHARED = "platform-wide-sso-secret"


def _fresh(monkeypatch, updater_secret, shared_secret):
    """Re-import the module: the secret is resolved once, at import."""
    if updater_secret is None:
        monkeypatch.delenv("SYSIBLE_UPDATER_SECRET", raising=False)
    else:
        monkeypatch.setenv("SYSIBLE_UPDATER_SECRET", updater_secret)
    if shared_secret is None:
        monkeypatch.delenv("SYSIBLE_SSO_SHARED_SECRET", raising=False)
    else:
        monkeypatch.setenv("SYSIBLE_SSO_SHARED_SECRET", shared_secret)
    import backend.app as mod
    return importlib.reload(mod)


def _hdrs(secret):
    return {"x-sysible-auth": secret, "x-sysible-role": "superuser",
            "x-sysible-user": "alice"}


class TestTheFallbackIsReported:
    def test_status_says_so_when_the_platform_wide_secret_is_in_use(self, monkeypatch):
        mod = _fresh(monkeypatch, None, SHARED)
        r = TestClient(mod.app).get("/api/status", headers=_hdrs(SHARED))
        assert r.status_code == 200, r.text
        assert r.json()["shared_secret_fallback"] is True, \
            "an operator cannot act on a warning that only exists in a log"

    def test_status_says_so_when_it_has_its_own_secret(self, monkeypatch):
        mod = _fresh(monkeypatch, SECRET, SHARED)
        r = TestClient(mod.app).get("/api/status", headers=_hdrs(SECRET))
        assert r.status_code == 200, r.text
        assert r.json()["shared_secret_fallback"] is False, \
            "a healthy install must not show a warning it has already fixed"


class TestTheSeparationItselfStillHolds:
    """The reporting is worth nothing if the separation stops working."""

    def test_the_platform_wide_secret_is_refused_once_it_has_its_own(self, monkeypatch):
        mod = _fresh(monkeypatch, SECRET, SHARED)
        r = TestClient(mod.app).post("/api/update-all", headers=_hdrs(SHARED))
        assert r.status_code == 401, \
            "the platform-wide secret still reaches the Docker socket"

    def test_no_secret_at_all_fails_closed(self, monkeypatch):
        mod = _fresh(monkeypatch, None, None)
        r = TestClient(mod.app).post("/api/update-all", headers=_hdrs(""))
        assert r.status_code == 503, \
            "an updater that accepts unauthenticated calls is a remote root shell"

    def test_an_operator_role_cannot_reach_it_even_with_the_secret(self, monkeypatch):
        """Enforced on BOTH sides rather than trusting the caller's own check."""
        mod = _fresh(monkeypatch, SECRET, SHARED)
        h = _hdrs(SECRET)
        h["x-sysible-role"] = "operator"
        r = TestClient(mod.app).post("/api/update-all", headers=h)
        assert r.status_code == 403, r.text

    def test_health_is_the_only_route_without_the_check(self, monkeypatch):
        """Pinned structurally: a tenth route added without _authorized() would
        be unauthenticated access to the host's Docker socket."""
        import pathlib
        import re
        src = (pathlib.Path(__file__).resolve().parents[1]
               / "backend" / "app.py").read_text(encoding="utf-8")
        unguarded = []
        for b in re.split(r"\n(?=@app\.(?:get|post|put|patch|delete)\()", src):
            m = re.match(r'@app\.(get|post|put|patch|delete)\("([^"]+)"', b)
            if m and "_authorized(" not in b:
                unguarded.append("%s %s" % (m.group(1).upper(), m.group(2)))
        assert unguarded == ["GET /api/health"], unguarded
