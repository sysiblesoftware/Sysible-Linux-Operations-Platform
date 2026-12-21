"""An Enrollment button, so a fleet is prepared before it fails.

Asked for as "Why are these hosts not prepared for baseline" and then "There
should be an Enrollment button in baseline to get the hosts prepared", after a
state read:

    ssh-hardening   v1 · on 9 hosts · could not run
    9 could not run

for exactly one reason, which the console finally said out loud:

    Salt is not installed on this host, so there is nothing to apply the state
    with. Baseline runs `salt-call --local` on each host it manages.

Baseline evaluates every declared state with salt-call ON the host, so Salt is a
hard prerequisite of every host it manages — and the only cure in the product
was a per-host button that appeared AFTER a run had already failed on that host.
Nine failures and nine clicks to fix what is one decision.

What these pin down:

  * the control is offered BEFORE anything fails, not only after. A button that
    only appears once the damage is done teaches the damage.
  * it names the hosts that are not ready, above the table, once.
  * it reports PER-HOST results. "Prepared 7 of 9" cannot say which two still
    have no Salt, which is the only thing worth knowing afterwards.
  * it sends host NAMES to the Controller, never a command — the Controller
    owns the only root channel to the fleet and builds what it runs.
"""
import importlib
import json
import os
import sqlite3
import sys
import threading
import time
import warnings

import pytest

import console

warnings.filterwarnings("ignore")
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

# THE REAL FUNCTION, CAPTURED AT IMPORT. The module fixture below replaces
# backend.controller.request_prepare with a stub, and backend.controller is ONE
# module object for the whole pytest process — so a test that imported it later
# and called request_prepare would be calling the stub and proving nothing.
import backend.controller as _ctl  # noqa: E402
_REAL_PREPARE = _ctl.request_prepare

SECRET = "s" * 32
PORT = 8896
OP = {"x-sysible-user": "alice", "x-sysible-role": "operator", "x-sysible-auth": SECRET}

NO_SALT = ("Salt is not installed on this host, so there is nothing to apply the "
           "state with. Baseline runs `salt-call --local` on each host it manages.")

FLEET = [
    {"id": "arch-lab-1", "label": "arch-lab-1", "environment": "Dev", "kind": "agent",
     "address": "10.0.0.1", "online": True},
    {"id": "rocky-lab-1", "label": "rocky-lab-1", "environment": "Dev", "kind": "agent",
     "address": "10.0.0.2", "online": True},
    {"id": "suse-lab-1", "label": "suse-lab-1", "environment": "Dev", "kind": "agent",
     "address": "10.0.0.3", "online": True},
]

# What the Controller is asked, recorded so the contract can be asserted.
ASKED = []
REPLY = {"ok": True}


def _playwright():
    try:
        import playwright.sync_api  # noqa: F401
        return True
    except ImportError:
        return False


pytestmark = pytest.mark.skipif(not _playwright(), reason="playwright not installed")


@pytest.fixture(scope="module")
def mod(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("prepare")
    os.environ.update(
        SYSIBLE_BASELINE_TRUST_GATEWAY_AUTH="1", SYSIBLE_SSO_SHARED_SECRET=SECRET,
        SYSIBLE_BASELINE_GATEWAY_SECRET=SECRET,
        SYSIBLE_BASELINE_AGENT_TOKEN="t" * 64, SYSIBLE_BASELINE_DATA=str(tmp))
    os.environ.pop("SYSIBLE_BASELINE_DB", None)
    for name in ("backend.env", "backend.identity", "backend.store", "backend.app"):
        if name in sys.modules:
            importlib.reload(sys.modules[name])
    import backend.app as m
    m = importlib.reload(m)
    m.store.init_db()
    _real = {k: getattr(m.controller, k)
             for k in ("list_targets", "request_apply", "request_prepare")}
    m.controller.list_targets = lambda _i: (FLEET, ["Dev"], None)
    m.controller.request_apply = lambda *a, **k: (True, "Applied.")

    def _prepare(identity, hosts):
        ASKED.append(list(hosts or []))
        return (REPLY.get("ok", True),
                REPLY.get("payload", {
                    "results": [
                        {"host_id": "arch-lab-1", "host": "arch-lab-1", "ok": True,
                         "detail": "Salt installed."},
                        # MULTI-LINE, like the real thing. The install script
                        # announces itself first ("Installing Salt with ...")
                        # and only then says what went wrong, so a reader that
                        # takes line ONE reports the package manager's name as
                        # the reason — see the test below.
                        {"host_id": "rocky-lab-1", "host": "rocky-lab-1", "ok": False,
                         "detail": "Installing Salt with dnf\n"
                                   "--- dnf output ---\n"
                                   "No supported package manager found."},
                    ],
                    "prepared": 1, "failed": 1, "total": 2}))

    m.controller.request_prepare = _prepare

    m.store.save_state("ssh-hardening", "service_ssh:\n  service.running: []\n",
                       "alice", source="yaml")
    m.store.assign("env:Dev", "ssh-hardening")

    db = sqlite3.connect(str(tmp / "baseline.db"))
    now = int(time.time())
    for host, ok, err in (("arch-lab-1", 0, NO_SALT), ("rocky-lab-1", 0, NO_SALT),
                          ("suse-lab-1", 1, None)):
        db.execute(
            "INSERT INTO runs(host_id,state_name,state_version,preview,started,finished,"
            "ok,changed,failed,error,states_json,actions_json) "
            "VALUES(?,?,1,0,?,?,?,0,0,?,'[]','[]')",
            (host, "ssh-hardening", now - 60, now - 60, ok, err))
    db.commit()
    db.close()
    yield m, tmp
    for k, v in _real.items():
        setattr(m.controller, k, v)


@pytest.fixture(scope="module")
def server(mod):
    import uvicorn
    m, _tmp = mod
    cfg = uvicorn.Config(m.app, host="127.0.0.1", port=PORT, log_level="error")
    srv = uvicorn.Server(cfg)
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.1)
    assert srv.started, "baseline did not come up"
    yield f"http://127.0.0.1:{PORT}"
    srv.should_exit = True
    t.join(timeout=10)


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright
    chrome = os.environ.get("SYSIBLE_TEST_CHROMIUM")
    with sync_playwright() as p:
        try:
            b = p.chromium.launch(**({"executable_path": chrome} if chrome else {}),
                                  args=["--no-sandbox"])
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"no chromium to drive ({e})")
        yield b
        b.close()


@pytest.fixture
def pg(browser, server):
    ASKED.clear()
    ctx = browser.new_context(viewport={"width": 1400, "height": 1100},
                              extra_http_headers=OP)
    page = ctx.new_page()
    errs = []
    page.on("pageerror", lambda e: errs.append(str(e)))
    page.goto(server + "/", wait_until="domcontentloaded")
    console.ready(page, "hosts")
    page.wait_for_timeout(400)
    yield page
    assert not errs, errs
    ctx.close()


# ---- the control is there, and says how many need it ----------------------

def test_the_hosts_view_offers_to_prepare_them(pg):
    btn = pg.locator("#prepfleet")
    assert btn.count() == 1, "there is no enrollment button"
    assert "Prepare 2 host" in btn.inner_text(), btn.inner_text()


def test_the_unprepared_hosts_are_named_once_above_the_table(pg):
    banner = pg.locator(".prepbanner")
    assert banner.count() == 1
    text = banner.inner_text()
    assert "2 hosts have" in text, text
    assert "could not run" in text, text


def test_a_ready_fleet_still_offers_the_control(pg):
    """A button that only appears once something has failed teaches the failure.
    With nothing outstanding it reads "Prepare hosts" and stays available."""
    pg.evaluate("() => { window.__runs = STATE.runs;"
                "         STATE.runs = STATE.runs.map(r => ({...r, error: null, ok: 1}));"
                "         renderAll(); }")
    pg.wait_for_timeout(200)
    assert pg.locator("#prepfleet").count() == 1
    assert pg.locator("#prepfleet").inner_text().strip() == "Prepare hosts"
    assert pg.locator(".prepbanner").count() == 0, "a healthy fleet is warned anyway"
    pg.evaluate("() => { STATE.runs = window.__runs; renderAll(); }")


# ---- what it asks the Controller for --------------------------------------

def test_it_asks_for_the_hosts_that_need_it_by_name(pg):
    pg.locator("#prepfleet").click()
    pg.wait_for_timeout(600)
    assert ASKED, "the button sent nothing"
    assert sorted(ASKED[-1]) == ["arch-lab-1", "rocky-lab-1"], ASKED[-1]
    assert "suse-lab-1" not in ASKED[-1], "it would reinstall Salt on a ready host"


def test_the_request_carries_host_names_and_nothing_else():
    """Baseline names hosts; the Controller builds what it runs. A shell string
    crossing this seam would make Baseline a second root on every host.

    Checked by calling the REAL request_prepare against a stub transport and
    reading the JSON that went out — a source scan would trip over the word
    "command" in a comment and prove nothing about the payload."""
    import backend.controller as ctl
    sent = {}

    class _Resp:
        status_code = 200

        @staticmethod
        def json():
            return {"results": [], "prepared": 0, "failed": 0, "total": 0}

    class _Client:
        def __init__(self, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, json=None, headers=None):
            sent["url"] = url
            sent["json"] = json
            sent["headers"] = headers
            return _Resp()

    real_httpx, real_secret = ctl.httpx, ctl._SSO_SECRET
    ctl.httpx = type("X", (), {"Client": _Client})
    ctl._SSO_SECRET = SECRET
    try:
        ok, payload = _REAL_PREPARE(
            type("I", (), {"user": "alice", "role": "operator"})(),
            ["arch-lab-1", "rocky-lab-1"])
    finally:
        ctl.httpx, ctl._SSO_SECRET = real_httpx, real_secret
    assert ok, payload
    assert sent["json"] == {"hosts": ["arch-lab-1", "rocky-lab-1"]}, sent["json"]
    assert sent["url"].endswith("/api/baseline/prepare"), sent["url"]
    assert sent["headers"]["X-Sysible-User"] == "alice"


def test_a_malformed_host_name_never_leaves_baseline():
    import backend.controller as ctl
    ok, msg = _REAL_PREPARE(
        type("I", (), {"user": "alice", "role": "operator"})(),
        ["good-1", "rm -rf /"])
    assert ok is False
    assert "rm -rf /" in msg


# ---- and what it says afterwards ------------------------------------------

def test_a_partly_successful_run_names_the_hosts_that_are_still_not_ready(pg):
    """"Prepared 1 of 2" cannot say WHICH one still has no Salt, and that is the
    only thing worth knowing afterwards.

    ON THE PAGE, not in the toast. The first version crammed every failure into
    one toast line, truncated to 120 characters each — so a fleet of nine
    failures was a sentence nobody could read, and an install log, which is the
    one thing that explains a failure, had nowhere to go at all."""
    pg.locator("#prepfleet").click()
    pg.wait_for_timeout(700)
    report = pg.locator(".prepreport").inner_text()
    assert "Prepared 1 of 2" in report, report
    assert "rocky-lab-1" in report, report
    assert "No supported package manager" in report, report
    assert "arch-lab-1" not in report, "a host that worked is listed as a problem"


def test_the_reason_shown_is_not_the_progress_banner(pg):
    """THE BUG THIS REPLACED. The console took `detail.split("\n")[0]` — and
    the first line of an install log is the script announcing what it is about
    to do, "Installing Salt with dnf". Seven hosts therefore reported their
    package manager's name as the reason they had failed, which is not a reason
    at all; the operator's screenshot read "Prepared 0 of 7. Still not ready:
    arch-lab-1 (Installing Salt with pacman); ..." and told them nothing."""
    pg.locator("#prepfleet").click()
    pg.wait_for_timeout(700)
    row = pg.locator(".prepreport .whyline").first.inner_text()
    assert "No supported package manager" in row, row
    assert "Installing Salt with" not in row, (
        "the console is still reporting the progress banner as the reason")


def test_the_whole_install_log_is_one_click_away(pg):
    """The summary line says what happened; only the package manager can say
    why, and that is the rest of what it printed."""
    pg.locator("#prepfleet").click()
    pg.wait_for_timeout(700)
    more = pg.locator(".prepreport details")
    assert more.count() == 1, "no way to see what the host actually said"
    more.first.click()
    pg.wait_for_timeout(200)
    assert "Installing Salt with dnf" in more.first.inner_text()


def test_the_report_can_be_dismissed(pg):
    """It is the record of one action, not a permanent part of the page."""
    pg.locator("#prepfleet").click()
    pg.wait_for_timeout(700)
    assert pg.locator(".prepreport").count() == 1
    pg.locator("#prepclose").click()
    pg.wait_for_timeout(300)
    assert pg.locator(".prepreport").count() == 0


def test_a_clean_run_says_so_without_listing_anything(pg):
    REPLY["payload"] = {"results": [{"host_id": "arch-lab-1", "host": "arch-lab-1",
                                     "ok": True, "detail": "Salt installed."}],
                        "prepared": 1, "failed": 0, "total": 1}
    try:
        pg.locator("#prepfleet").click()
        pg.wait_for_timeout(700)
        msg = pg.locator("#msg").inner_text()
        assert "Prepared 1 host" in msg, msg
        assert "Still not ready" not in msg, msg
    finally:
        REPLY.pop("payload", None)


def test_a_controller_that_refuses_is_reported_not_swallowed(pg):
    REPLY["ok"] = False
    REPLY["payload"] = "The Controller refused this request for your account."
    try:
        pg.locator("#prepfleet").click()
        pg.wait_for_timeout(700)
        assert "refused" in pg.locator("#msg").inner_text()
        # ...and the button comes back, so it can be retried.
        assert not pg.locator("#prepfleet").is_disabled()
    finally:
        REPLY["ok"] = True
        REPLY.pop("payload", None)
