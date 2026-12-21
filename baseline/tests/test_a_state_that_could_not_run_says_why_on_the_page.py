"""Nine hosts, nine verdicts, and not one word of why.

Reported as "Sysible Baseline still doesn't seem to be working", with a
screenshot of ssh-hardening reading:

    v1 · on 9 hosts · could not run
    7 could not run · 2 as declared

    arch-lab-1   just now                             could not run
    arch-lab-2   just now                             could not run
    rocky-lab-1  just now                             could not run
    ...
    suse-lab-1   just now                              as declared

Two of nine worked, so nothing global was broken — and the screen could not say
what was wrong with the other seven. The reason was computed (hostStateStatus
returns it as `note`) and rendered only in the single-host pane, one click away,
per host. Seven clicks to learn whether it is one problem or seven.

Worse, the seven can be DIFFERENT problems with opposite fixes: "Salt is not
installed on this host" means install Salt, "the controller could not run it"
means look at the Controller. Rolled into one red count they are
indistinguishable.

So the reason now rides the row, and the distinct reasons are tallied under the
headline. Driven through the real console in a real browser.
"""
import importlib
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

SECRET = "s" * 32
PORT = 8893
OP = {"x-sysible-user": "alice", "x-sysible-role": "operator", "x-sysible-auth": SECRET}

# The reported shape: two hosts fine, the rest failing for two DIFFERENT reasons.
FLEET = [
    {"id": "suse-lab-1", "label": "suse-lab-1", "environment": "Dev", "kind": "agent",
     "address": "10.0.0.1", "online": True},
    {"id": "suse-lab-2", "label": "suse-lab-2", "environment": "Dev", "kind": "agent",
     "address": "10.0.0.2", "online": True},
    # rocky-lab-1 FIRST among the failures, and it is the one-host reason. The
    # order matters: with the two-host reason first, an unsorted list would
    # happen to look sorted and the worst-first test would prove nothing.
    {"id": "rocky-lab-1", "label": "rocky-lab-1", "environment": "Dev", "kind": "agent",
     "address": "10.0.0.5", "online": True},
    {"id": "arch-lab-1", "label": "arch-lab-1", "environment": "Dev", "kind": "agent",
     "address": "10.0.0.3", "online": True},
    {"id": "arch-lab-2", "label": "arch-lab-2", "environment": "Dev", "kind": "agent",
     "address": "10.0.0.4", "online": True},
]

NO_SALT = ("Salt is not installed on this host, so there is nothing to apply the "
           "state with.")
NO_DISPATCH = "the agent never answered"


def _playwright():
    try:
        import playwright.sync_api  # noqa: F401
        return True
    except ImportError:
        return False


pytestmark = pytest.mark.skipif(not _playwright(), reason="playwright not installed")


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    import uvicorn
    tmp = tmp_path_factory.mktemp("whyline")
    os.environ.update(
        SYSIBLE_BASELINE_TRUST_GATEWAY_AUTH="1", SYSIBLE_SSO_SHARED_SECRET=SECRET,
        SYSIBLE_BASELINE_GATEWAY_SECRET=SECRET,
        SYSIBLE_BASELINE_AGENT_TOKEN="t" * 64, SYSIBLE_BASELINE_DATA=str(tmp))
    os.environ.pop("SYSIBLE_BASELINE_DB", None)
    for mod in ("backend.env", "backend.identity", "backend.store", "backend.app"):
        if mod in sys.modules:
            importlib.reload(sys.modules[mod])
    import backend.app as m
    m = importlib.reload(m)
    m.store.init_db()
    # Saved and restored: m.controller is one module object for the whole pytest
    # process, so a plain assignment would leak this fleet into every later test.
    _real = {k: getattr(m.controller, k) for k in ("list_targets", "request_apply")}
    m.controller.list_targets = lambda _i: (FLEET, ["Dev"], None)
    m.controller.request_apply = lambda *a, **k: (True, "Applied.")

    m.store.save_state("ssh-hardening", "service_ssh:\n  service.running: []\n",
                       "alice", source="yaml")
    m.store.assign("env:Dev", "ssh-hardening")

    db = sqlite3.connect(str(tmp / "baseline.db"))
    now = int(time.time())
    rows = [
        ("suse-lab-1", 1, 0, None),
        ("suse-lab-2", 1, 0, None),
        ("arch-lab-1", 0, 0, NO_SALT),
        ("arch-lab-2", 0, 0, NO_SALT),
        ("rocky-lab-1", 0, 0, NO_DISPATCH),
    ]
    for host, ok, failed, err in rows:
        db.execute(
            "INSERT INTO runs(host_id,state_name,state_version,preview,started,finished,"
            "ok,changed,failed,error,states_json,actions_json) "
            "VALUES(?,?,1,0,?,?,?,0,?,?,'[]','[]')",
            (host, "ssh-hardening", now - 60, now - 60, ok, failed, err))
    db.commit()
    db.close()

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
    for k, v in _real.items():
        setattr(m.controller, k, v)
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
    ctx = browser.new_context(viewport={"width": 1400, "height": 1200},
                              extra_http_headers=OP)
    page = ctx.new_page()
    errs = []
    page.on("pageerror", lambda e: errs.append(str(e)))
    page.goto(server + "/", wait_until="domcontentloaded")
    console.ready(page, "hosts")
    console.open_state(page, "ssh-hardening")
    page.wait_for_timeout(400)
    yield page
    assert not errs, errs
    ctx.close()


def test_the_page_renders_the_reported_shape(pg):
    """Guard on the fixture: if this stops reading 3/2 the rest proves nothing."""
    tally = pg.locator(".tally").inner_text()
    assert "3 could not run" in tally, tally
    assert "2 as declared" in tally, tally


def test_each_failing_host_carries_its_reason_on_the_row(pg):
    rows = pg.locator(".box .ln").all_inner_texts()
    byhost = {r.split("\n")[0].split(" ")[0]: r for r in rows if r.strip()}
    assert "Salt is not installed" in byhost["arch-lab-1"], byhost["arch-lab-1"]
    assert "Salt is not installed" in byhost["arch-lab-2"]
    assert NO_DISPATCH in byhost["rocky-lab-1"], byhost["rocky-lab-1"]


def test_a_host_that_is_fine_is_not_given_a_reason(pg):
    """A reason beside a green verdict reads as a problem.

    Checked as "no reason element at all", not as "not these two strings": an
    "as declared" row's own note is `the last run changed nothing`, so a version
    that rendered every note would still pass a check for the failure texts.
    """
    for host in ("suse-lab-1", "suse-lab-2"):
        row = pg.locator(".box .ln", has_text=host).first
        assert row.locator(".whyline").count() == 0, row.inner_text()
    # ...and the failing ones do have exactly one.
    assert pg.locator(".box .ln", has_text="arch-lab-1").first \
             .locator(".whyline").count() == 1


def test_the_headline_tallies_the_distinct_reasons(pg):
    """"7 could not run" is a count of a problem, not a description of one — and
    the seven can be two problems with opposite fixes."""
    whys = pg.locator(".whys").inner_text()
    assert "2" in whys and "Salt is not installed" in whys, whys
    assert "1" in whys and NO_DISPATCH in whys, whys


def test_the_worst_reason_is_listed_first(pg):
    """Sorted by how many hosts it accounts for, so the biggest single fix is the
    first line rather than wherever the hosts happened to sort."""
    lines = [l for l in pg.locator(".whys .whyline").all_inner_texts() if l.strip()]
    assert len(lines) == 2, lines
    assert "Salt is not installed" in lines[0], lines


def test_the_reason_is_not_cut_off_on_a_narrow_window(pg):
    """.ln is a flex row: without a full-width basis the three parts share one
    line and the reason is squeezed to nothing — which is how a reason that is
    rendered still cannot be read."""
    pg.set_viewport_size({"width": 560, "height": 1000})
    pg.wait_for_timeout(250)
    box = pg.locator(".box .ln", has_text="arch-lab-1").first
    assert "Salt is not installed" in box.inner_text()
    width = pg.evaluate(
        "() => { const e = [...document.querySelectorAll('.ln .whyline')][0];"
        "        return e ? e.getBoundingClientRect().width : 0; }")
    assert width > 150, f"the reason was squeezed to {width}px"
