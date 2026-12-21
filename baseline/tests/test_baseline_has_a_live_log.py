"""What this service is doing, where a person can read it.

Asked for as: "There are no live logs that I have in the other apps".

The Controller has an activity feed and its own service log. Baseline had
neither — so when it reported "could not run" on nine hosts there was nowhere to
see what it had asked the Controller, what came back, or when. Working that out
took a day and two screenshots.

What these pin down:

  * the seam is logged. An apply and a prepare each leave a line saying what was
    asked and what the answer was, because that is the pair that was missing.
  * nothing a log holds is a credential. The ring is served to any operator of
    this console, and this service holds a gateway secret and an agent token.
  * a log that cannot be written never breaks what it is logging.
  * the view says what it is NOT showing: the ring lives in memory, so an empty
    log after a restart is not the same as a quiet service.
"""
import importlib
import logging
import os
import sys
import warnings

import pytest

warnings.filterwarnings("ignore")
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

SECRET = "s" * 40
TOKEN = "t" * 64


@pytest.fixture()
def applog():
    from backend import applog as m
    m = importlib.reload(m)
    m.install("sysible.baseline")
    m.clear()
    yield m
    m.clear()


@pytest.fixture()
def log():
    return logging.getLogger("sysible.baseline")


# ---- the ring --------------------------------------------------------------

def test_a_line_is_kept_and_served(applog, log):
    log.info("apply web-01 preview=False")
    out = applog.tail()
    assert "apply web-01" in out
    assert "INFO" in out


def test_each_line_appears_exactly_once(applog, log):
    """Attaching the handler to a named logger AND to the root writes every line
    twice, because a record propagates to both. A doubled log is a log nobody
    trusts the count of."""
    log.info("once please")
    assert applog.tail().count("once please") == 1


def test_installing_twice_does_not_double_anything(applog, log):
    applog.install("sysible.baseline")
    applog.install()
    log.info("still once")
    assert applog.tail().count("still once") == 1


def test_the_ring_is_bounded(applog, log, monkeypatch):
    monkeypatch.setattr(applog, "_ring", type(applog._ring)(maxlen=5))
    for i in range(20):
        log.info("line %d", i)
    out = applog.tail()
    assert "line 19" in out
    assert "line 0" not in out, "the ring grew without bound"


def test_the_stats_say_when_the_oldest_is_being_dropped(applog, log, monkeypatch):
    monkeypatch.setattr(applog, "_ring", type(applog._ring)(maxlen=3))
    monkeypatch.setattr(applog, "MAX_LINES", 3)
    for i in range(5):
        log.info("line %d", i)
    st = applog.stats()
    assert st["held"] == 3 and st["full"] is True


def test_a_handler_that_cannot_format_does_not_raise(applog, log):
    """A logging handler that can throw turns every logging call in the service
    into a possible failure.

    The RING handler is what is under test, so it is called directly: routing a
    bad log call through logging would measure pytest's capture handler, which
    re-raises formatting errors on purpose.
    """
    handler = next(h for h in logging.getLogger().handlers
                   if getattr(h, "_sysible_ring", False))
    bad = logging.LogRecord("sysible.baseline", logging.INFO, __file__, 1,
                            "bad format %d", ("not a number",), None)
    handler.emit(bad)                              # must not raise
    log.info("after the bad one")
    assert "after the bad one" in applog.tail()


def test_a_record_the_ring_cannot_keep_does_not_stop_the_service(applog, log,
                                                                 monkeypatch):
    """Anything at all going wrong inside the handler, not just formatting."""
    handler = next(h for h in logging.getLogger().handlers
                   if getattr(h, "_sysible_ring", False))
    monkeypatch.setattr(applog, "_redact", lambda t: 1 / 0)
    handler.emit(logging.LogRecord("x", logging.INFO, __file__, 1, "boom", (), None))


# ---- credentials never reach the ring --------------------------------------

def test_the_gateway_secret_is_redacted(applog, log, monkeypatch):
    monkeypatch.setenv("SYSIBLE_BASELINE_GATEWAY_SECRET", SECRET)
    log.info("asking the controller with %s", SECRET)
    out = applog.tail()
    assert SECRET not in out
    assert "redacted" in out


def test_the_agent_token_is_redacted(applog, log, monkeypatch):
    monkeypatch.setenv("SYSIBLE_BASELINE_AGENT_TOKEN", TOKEN)
    log.info("Authorization: Bearer %s", TOKEN)
    assert TOKEN not in applog.tail()


def test_a_short_value_is_not_treated_as_a_secret(applog, log, monkeypatch):
    """A 4-character secret would turn every line into asterisks."""
    monkeypatch.setenv("SYSIBLE_BASELINE_AGENT_TOKEN", "abc")
    log.info("abc is a common substring in abcdef")
    assert "abcdef" in applog.tail()


# ---- the seam that was missing ---------------------------------------------

def test_an_apply_leaves_a_trail(applog, monkeypatch):
    import backend.controller as ctl

    class _Resp:
        status_code = 200

        @staticmethod
        def json():
            return {"detail": "Applied on 1 host(s)."}

    class _Client:
        def __init__(self, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, *a, **k):
            return _Resp()

    monkeypatch.setattr(ctl, "httpx", type("X", (), {"Client": _Client}))
    monkeypatch.setattr(ctl, "_SSO_SECRET", SECRET)
    ok, _ = ctl.request_apply(type("I", (), {"user": "a", "role": "operator"})(),
                              "web-01")
    assert ok
    out = applog.tail()
    assert "apply" in out and "web-01" in out
    assert "Applied on 1 host(s)" in out, out


def test_an_unreachable_controller_leaves_a_trail(applog, monkeypatch):
    import backend.controller as ctl

    class _Client:
        def __init__(self, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, *a, **k):
            raise ConnectionError("no route to host")

    monkeypatch.setattr(ctl, "httpx", type("X", (), {"Client": _Client}))
    monkeypatch.setattr(ctl, "_SSO_SECRET", SECRET)
    ok, msg = ctl.request_apply(type("I", (), {"user": "a", "role": "operator"})(),
                                "web-01")
    assert ok is False
    out = applog.tail()
    assert "no route to host" in out, out
    assert "WARNING" in out


def test_a_prepare_logs_only_the_hosts_that_failed(applog, monkeypatch):
    """A log that repeats every success is a log nobody scrolls to the end of."""
    import backend.controller as ctl

    class _Resp:
        status_code = 200

        @staticmethod
        def json():
            return {"prepared": 1, "total": 2, "results": [
                {"host": "arch-lab-1", "ok": True, "detail": "Salt installed."},
                {"host": "rocky-lab-1", "ok": False,
                 "detail": "No supported package manager found."}]}

    class _Client:
        def __init__(self, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, *a, **k):
            return _Resp()

    monkeypatch.setattr(ctl, "httpx", type("X", (), {"Client": _Client}))
    monkeypatch.setattr(ctl, "_SSO_SECRET", SECRET)
    ok, _ = ctl.request_prepare(type("I", (), {"user": "a", "role": "operator"})(),
                                ["arch-lab-1", "rocky-lab-1"])
    assert ok
    out = applog.tail()
    assert "prepared 1 of 2" in out
    assert "rocky-lab-1: No supported package manager" in out, out
    assert "arch-lab-1: Salt installed" not in out


# ---- the route --------------------------------------------------------------
#
# ROUTE_SECRET is the SAME "s" * 32 every other file in this suite uses, and the
# fixture below puts the environment back.
#
# Both of those are the fix for a real break this file caused. It set
# SYSIBLE_BASELINE_GATEWAY_SECRET to a value of its own with a bare
# os.environ.update and never cleaned it up. identity.py prefers that
# app-specific variable over the platform-wide SYSIBLE_SSO_SHARED_SECRET, so
# every later file in the run — which sets only the platform-wide one — stood up
# a server expecting this file's secret while sending its own, and got 401. That
# cost four failures and fifteen setup errors in files that had nothing to do
# with logging, and each of them passed when run alone.

ROUTE_SECRET = "s" * 32


@pytest.fixture()
def api(monkeypatch, tmp_path):
    """A TestClient on a FRESH backend, with the environment handed back.

    monkeypatch.setenv, not os.environ.update: this reloads backend.identity,
    which reads the gateway secret at import, so the value has to be gone again
    before the next file reloads it."""
    from starlette.testclient import TestClient

    monkeypatch.setenv("SYSIBLE_BASELINE_TRUST_GATEWAY_AUTH", "1")
    monkeypatch.setenv("SYSIBLE_SSO_SHARED_SECRET", ROUTE_SECRET)
    monkeypatch.setenv("SYSIBLE_BASELINE_GATEWAY_SECRET", ROUTE_SECRET)
    monkeypatch.setenv("SYSIBLE_BASELINE_AGENT_TOKEN", TOKEN)
    monkeypatch.setenv("SYSIBLE_BASELINE_DATA", str(tmp_path))
    monkeypatch.delenv("SYSIBLE_BASELINE_DB", raising=False)

    names = ("backend.env", "backend.identity", "backend.store", "backend.applog",
             "backend.controller", "backend.app")
    import backend.app as m
    m = importlib.reload(m)
    for name in names:
        if name in sys.modules:
            importlib.reload(sys.modules[name])
    m = importlib.reload(sys.modules["backend.app"])
    with TestClient(m.app) as c:
        yield c
    # ...and reload once more on the way out, so the next file does not inherit
    # a module that was built against this file's environment.
    for name in names:
        if name in sys.modules:
            importlib.reload(sys.modules[name])


def test_the_route_serves_the_ring_and_says_what_it_holds(api):
    logging.getLogger("sysible.baseline").info("a line for the route")
    r = api.get("/api/logs", headers={"x-sysible-user": "alice",
                                      "x-sysible-role": "auditor",
                                      "x-sysible-auth": ROUTE_SECRET})
    assert r.status_code == 200, r.text
    body = r.json()
    assert "a line for the route" in body["log"]
    # The view needs these to say what it is NOT showing.
    assert body["capacity"] >= 1 and body["since"] > 0
    assert "held" in body and "full" in body


def test_the_log_is_not_public(api):
    assert api.get("/api/logs").status_code in (401, 403)


# ---- the view says what it does not show ------------------------------------

def test_the_console_says_the_ring_is_lost_on_a_restart():
    """An empty log after a restart must not read as a quiet service."""
    from backend import ui
    src = open(os.path.join(HERE, "backend", "ui.py"), encoding="utf-8").read()
    assert "a restart empties it" in src
    assert "not the same as a quiet service" in src
    assert "viewLogs" in src and "data-nav=logs" in src
