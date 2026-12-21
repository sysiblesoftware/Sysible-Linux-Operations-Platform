"""Every log this platform keeps is readable from the Visualizer's Logs view.

    "There are no live logs that I have in the other apps."

Before this there were two. The Controller had a service log and SLEP had
per-run logs; Baseline, Flashback, Connect and this console had nothing, and
the "Log…" button was offered on all five apps and failed on three of them. The
same week, Baseline told its operator "could not run" on nine hosts and the one
console whose job is activity and logs could show that verdict and not one word
of what Baseline had actually asked the Controller.

Two things are guarded here:

1. The SET. Which logs exist is decided once, on the server, and served to the
   page — because the per-tab button's hard-coded list is exactly how a control
   came to be offered where it could not work.
2. The REFUSALS. A log that cannot be read says which of the two reasons it is:
   nobody has logged anything yet, or the app could not be reached. Those look
   identical from outside an in-memory ring unless one of them says so, and
   conflating them is what sent somebody hunting a broken app that was simply
   quiet.
"""
import os
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

SECRET = "shhh-gateway-secret"


@pytest.fixture
def mod(monkeypatch):
    import backend.identity as identity
    import backend.sources as sources
    monkeypatch.setattr(identity, "_TRUST_GATEWAY", True)
    monkeypatch.setattr(identity, "_SSO_SECRET", SECRET)
    monkeypatch.setattr(sources, "_SSO_SECRET", SECRET)
    import backend.app as app_mod
    return app_mod, sources


@pytest.fixture
def client(mod):
    return TestClient(mod[0].app)


def hdr(user="alice", role="operator", secret=SECRET):
    return {"X-Sysible-Auth": secret, "X-Sysible-User": user, "X-Sysible-Role": role}


# ---- the set of logs -------------------------------------------------------
def test_the_view_is_told_which_logs_exist(client):
    """Served, not hard-coded in the page. The per-tab Log button was once a
    list in the stylesheet-adjacent JS and the server's set was another; they
    disagreed, and the button was offered on three apps with no log."""
    r = client.get("/api/log-sources", headers=hdr())
    assert r.status_code == 200
    keys = [s["key"] for s in r.json()["sources"]]
    assert keys == ["controller", "slep", "connect", "flashback", "baseline",
                    "visualizer"], keys
    for s in r.json()["sources"]:
        assert s["label"].strip(), s


def test_this_console_is_in_its_own_list(mod, client):
    """It aggregates other apps and keeps no activity trail of its own, so it is
    absent from APPS — and was therefore the one log the log console could not
    show. It is also the only one still readable when the gateway is the fault,
    which is when you most want a log."""
    app_mod, sources = mod
    assert sources.SELF_KEY not in sources.APPS
    srcs = client.get("/api/log-sources", headers=hdr()).json()["sources"]
    me = [s for s in srcs if s["key"] == sources.SELF_KEY]
    assert len(me) == 1, srcs
    assert "this console" in me[0]["label"]


def test_the_source_list_needs_an_identity(client):
    assert client.get("/api/log-sources").status_code == 401
    assert client.get("/api/log-sources",
                      headers=hdr(secret="wrong")).status_code == 401


def test_an_auditor_may_read_the_logs(client):
    """Read-only oversight is exactly an auditor's job, and the rings redact
    this platform's own secrets before a line is kept."""
    assert client.get("/api/log-sources",
                      headers=hdr(role="auditor")).status_code == 200
    assert client.get("/api/logs", headers=hdr(role="auditor")).status_code == 200


# ---- reading one ------------------------------------------------------------
def test_this_consoles_own_log_is_read_without_a_network_hop(mod, monkeypatch):
    """No HTTP to ourselves. Going out through the gateway and back would make
    the console's own log the one source that fails when the gateway is what
    broke."""
    app_mod, sources = mod
    called = []
    monkeypatch.setattr(sources, "_get",
                        lambda *a, **k: (called.append(a), ("", None))[1])
    import backend.applog as applog
    applog.clear()
    import logging
    logging.getLogger("sysible.visualizer").info("a line only this test wrote")
    c = TestClient(app_mod.app)
    r = c.get("/api/log?app=visualizer", headers=hdr())
    assert r.status_code == 200
    assert "a line only this test wrote" in r.text
    assert not called, "the console fetched its own log over the network"


def test_an_empty_ring_explains_itself_instead_of_erroring(mod, monkeypatch):
    """An empty ring is a fact about the app, not a failure to reach it. As an
    error it rendered as a red "No log", which is the confusion this console
    exists to end: from outside, "nothing has happened" and "it restarted a
    second ago" are indistinguishable unless one of them says so."""
    app_mod, sources = mod
    monkeypatch.setattr(sources, "_get", lambda *a, **k: ({"log": ""}, None))
    c = TestClient(app_mod.app)
    r = c.get("/api/log?app=baseline", headers=hdr())
    assert r.status_code == 200, r.text
    assert "logged nothing since it last started" in r.text
    assert "held in memory" in r.text


def test_an_unreachable_app_is_an_error_not_an_empty_log(mod, monkeypatch):
    """The other half of the pair. Showing a blank pane here would say the app
    had nothing to report when in fact nobody asked it."""
    app_mod, sources = mod
    monkeypatch.setattr(sources, "_get",
                        lambda *a, **k: (None, "connect timed out"))
    c = TestClient(app_mod.app)
    r = c.get("/api/log?app=flashback", headers=hdr())
    assert r.status_code == 502
    assert "timed out" in r.text


def test_a_ring_body_is_unwrapped_from_its_json(mod, monkeypatch):
    """The ring apps answer {"log": "..."} and the Controller answers plain
    text. The console must not have to know which is which."""
    app_mod, sources = mod
    monkeypatch.setattr(sources, "_get",
                        lambda *a, **k: ({"log": "line one\nline two\n",
                                          "held": 2}, None))
    c = TestClient(app_mod.app)
    r = c.get("/api/log?app=connect", headers=hdr())
    assert r.status_code == 200
    assert r.text == "line one\nline two\n", r.text


def test_connect_is_read_over_https(mod, monkeypatch):
    """Connect serves a self-signed cert on the host, like the Controller and
    SLEP. Fetching it as plain HTTP is a connection refused, which would have
    been reported as "Connect has no log"."""
    app_mod, sources = mod
    seen = {}

    def fake_get(url, *a, **k):
        seen["url"] = url
        return {"log": "x"}, None

    monkeypatch.setattr(sources, "_get", fake_get)
    c = TestClient(app_mod.app)
    c.get("/api/log?app=connect", headers=hdr())
    assert seen["url"].startswith("https://"), seen
    assert seen["url"].endswith("/api/logs"), seen


def test_an_app_that_is_not_a_log_source_is_refused(client):
    assert client.get("/api/log?app=nonesuch", headers=hdr()).status_code == 404


def test_a_slep_run_reference_is_still_validated(client):
    """SLEP's logs are per run, so `ref` reaches a path segment. It was and
    stays the one source that takes an argument from the browser."""
    r = client.get("/api/log?app=slep&ref=../../etc/passwd", headers=hdr())
    assert r.status_code == 502
    assert "not a valid run reference" in r.text


# ---- the view in the page ---------------------------------------------------
import re  # noqa: E402
from pathlib import Path  # noqa: E402

SRC = (Path(__file__).resolve().parents[1] / "backend" / "ui.py").read_text(encoding="utf-8")


def _fn(name: str) -> str:
    """One JS function's body, from its `function` line to the `}` in column 0.

    The name is anchored to the `(` that follows it: without that,
    `loadLog` matched `loadLogSources` — the wrong function, 40 lines
    earlier, and three assertions here passed or failed on it."""
    i = SRC.index(name if name.endswith(")") else name + "(")
    return SRC[i:SRC.index("\n}", i) + 2]


def test_the_logs_card_opens_the_logs_view():
    """It used to call select() on the first app, which opened ACTIVITY — the
    card for logs did not show a log. Its own subtitle admitted it: "Opened from
    a row in Activity"."""
    home = _fn("function showHome")
    assert "showLogs()" in home, "the Logs card still does not open the Logs view"
    assert "select(APPS.length?APPS[0].key:null); }))" not in home


def test_the_view_asks_the_server_for_its_sources():
    assert "/api/log-sources" in SRC
    assert "LOGSOURCES=(await jget" in SRC


def test_following_stops_when_you_leave_the_view():
    """A five-second poll left running behind another view is a request every
    five seconds for a pane nobody is looking at."""
    for name in ("function showHome", "function select(key)",
                 "async function showDiagrams"):
        assert "stopLogFollow()" in _fn(name), f"{name} leaves the log polling"


def test_following_stops_when_the_log_cannot_be_read():
    """A red box reappearing every five seconds is not more informative than
    one red box."""
    body = _fn("async function loadLog")
    assert body.count("stopLogFollow()") >= 2, body


def test_the_pane_opens_at_the_newest_lines():
    """Newest last. Opening at the top shows the oldest thing that happened,
    which is never why the log was opened."""
    assert "pre.scrollTop=pre.scrollHeight" in _fn("async function loadLog")


def test_slep_asks_for_a_run_in_a_field_not_a_prompt():
    """The per-tab button used prompt(), which makes Follow impossible: a modal
    dialog on every refresh."""
    body = _fn("async function loadLog")
    assert "prompt(" not in body, body
    assert "id=logref" in SRC


def test_slep_says_why_it_needs_one():
    """Rather than showing an empty pane, which reads as "SLEP has no log"."""
    body = _fn("async function loadLog")
    assert "one log per run" in body


def test_the_log_can_be_copied():
    """Every log and output pane in this platform has a Copy button; a log you
    cannot get out of the browser is a log you cannot paste into a ticket."""
    assert "id=logcopy" in SRC
    assert "navigator.clipboard.writeText" in _fn("function wireLogs")


def test_the_toolbar_is_wired_before_the_first_paint():
    """wireLogs() binds the select, the field and the buttons. Called from
    showLogs() instead, a control clicked on the first visit would do nothing."""
    assert "wireLogs()" in _fn("async function boot")


def test_the_sources_are_loaded_before_the_cards_are_drawn():
    """The Logs card counts them. Loaded after showHome(), the subtitle fills in
    a beat later and the page reads as still loading."""
    boot = _fn("async function boot")
    # The CALL, anchored to its own line: the comment above it says "Before
    # showHome()", and a bare substring search found that comment instead.
    assert boot.index("await loadLogSources();") < boot.index("\n  showHome();")
