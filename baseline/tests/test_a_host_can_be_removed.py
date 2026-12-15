"""A decommissioned host stops being configured, and can be seen to be.

REPORTED about Flashback -- "there is no way to remove hosts from flashback" --
with "I'm guessing baseline is the same". It is, and this side is the quieter
half: worse in one way and milder in another.

MILDER, because nothing here fills a disk. The host's own history is a record of
runs, and records are meant to persist.

WORSE, because the host DISAPPEARS. Every screen in the console draws its hosts
from the Controller's live fleet, so a decommissioned machine vanishes from all
of them -- while its rows in `assignments` stay exactly where they were, and
/api/agent/desired still answers them, by host id, with no enrolment check at
all. The host is gone from every screen and still configured. A host id that
comes round again -- and SLEP's VM builds mint ids -- inherits the old one's
states and applies them.

So two things are needed, and the first is not the delete: the leftovers have to
be VISIBLE before anything can be done about them.

RUNS ARE KEPT, the rule delete_state already follows: they are the record of
what happened on a host, not part of the declaration, and deleting history
because its subject went away is how an audit trail becomes useless.

Run: pytest baseline/tests/test_a_host_can_be_removed.py
"""
import importlib
import importlib.util
import os
import sys

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

SECRET = "s" * 32
TOKEN = "t" * 64
OP = {"x-sysible-user": "alice", "x-sysible-role": "operator", "x-sysible-auth": SECRET}
RO = {"x-sysible-user": "ozzy", "x-sysible-role": "auditor", "x-sysible-auth": SECRET}
AGENT = {"authorization": "Bearer " + TOKEN}


@pytest.fixture()
def cl(tmp_path):
    from starlette.testclient import TestClient
    os.environ.update(
        SYSIBLE_BASELINE_TRUST_GATEWAY_AUTH="1",
        SYSIBLE_SSO_SHARED_SECRET=SECRET,
        SYSIBLE_BASELINE_AGENT_TOKEN=TOKEN,
        SYSIBLE_BASELINE_DATA=str(tmp_path),
    )
    os.environ.pop("SYSIBLE_BASELINE_DB", None)
    for mod in ("backend.env", "backend.identity", "backend.store",
                "backend.controller", "backend.app"):
        if mod in sys.modules:
            importlib.reload(sys.modules[mod])
    import backend.app as m
    m = importlib.reload(m)
    m.store.init_db()
    with TestClient(m.app, base_url="http://slop.lan") as c:
        c._mod = m
        yield c


def _fleet(cl, monkeypatch, ids, note=None, configured=True):
    m = cl._mod
    monkeypatch.setattr(m.controller, "configured", lambda: configured)
    monkeypatch.setattr(m.controller, "list_targets",
                        lambda who: ([{"id": i, "label": i, "environment": "",
                                       "kind": "agent", "address": "",
                                       "online": True} for i in ids], [], note))


def _assign(cl, target, state="hardening"):
    m = cl._mod
    m.store.save_state(state, "x:\n  test.succeed_without_changes: []\n", author="alice")
    m.store.assign(target, state)


# ---------------------------------------------------------------------------
# first: the leftovers have to be visible at all
# ---------------------------------------------------------------------------
def test_an_assignment_whose_host_is_gone_is_reported(cl, monkeypatch):
    _assign(cl, "old-vm")
    _fleet(cl, monkeypatch, ["web-01"])
    d = cl.get("/api/targets", headers=OP).json()
    assert d["fleet_known"] is True
    assert d["orphans"] == ["old-vm"], d
    assert [h["id"] for h in d["hosts"]] == ["web-01"]


def test_an_environment_assignment_is_not_a_leftover(cl, monkeypatch):
    """`env:prod` is a target with no host by design, not a host that went."""
    _assign(cl, "env:prod")
    _fleet(cl, monkeypatch, ["web-01"])
    assert cl.get("/api/targets", headers=OP).json()["orphans"] == []


def test_a_controller_outage_does_not_report_the_whole_fleet_as_leftovers(cl, monkeypatch):
    """Every failure path returns an EMPTY host list. Without fleet_known the
    console would offer to clear the assignments of a working fleet."""
    _assign(cl, "web-01")
    _fleet(cl, monkeypatch, [], note="could not reach the Controller (ConnectError)")
    d = cl.get("/api/targets", headers=OP).json()
    assert d["fleet_known"] is False
    assert d["orphans"] == [], d


def test_with_no_controller_nothing_is_a_leftover(cl, monkeypatch):
    """There is no fleet to be absent from."""
    _assign(cl, "old-vm")
    _fleet(cl, monkeypatch, [], configured=False)
    d = cl.get("/api/targets", headers=OP).json()
    assert d["fleet_known"] is False and d["orphans"] == []


# ---------------------------------------------------------------------------
# ...then it can be cleared
# ---------------------------------------------------------------------------
def test_forgetting_a_host_stops_it_being_configured(cl, monkeypatch):
    m = cl._mod
    _assign(cl, "old-vm")
    assert m.store.states_for("old-vm") == ["hardening"]
    _fleet(cl, monkeypatch, ["web-01"])
    r = cl.delete("/api/hosts/old-vm", headers=OP)
    assert r.status_code == 200, r.text
    assert r.json()["unassigned"] == ["hardening"]
    assert m.store.states_for("old-vm") == []


def test_an_agent_asking_for_that_host_is_told_nothing(cl, monkeypatch):
    """THE POINT. /api/agent/desired answers by host id with no enrolment check,
    so until the assignment goes, the host -- or the next host to be given its
    id -- is still handed states to apply."""
    _assign(cl, "old-vm")
    before = cl.get("/api/agent/desired", params={"host_id": "old-vm"}, headers=AGENT)
    assert [a["state"] for a in before.json()["apply"]] == ["hardening"]
    _fleet(cl, monkeypatch, ["web-01"])
    assert cl.delete("/api/hosts/old-vm", headers=OP).status_code == 200
    after = cl.get("/api/agent/desired", params={"host_id": "old-vm"}, headers=AGENT)
    assert after.json()["apply"] == [], after.text


def test_its_runs_are_kept(cl, monkeypatch):
    """What happened on a host is not part of what was declared for it."""
    m = cl._mod
    _assign(cl, "old-vm")
    m.store.start_run("old-vm", "hardening", 1, False)
    _fleet(cl, monkeypatch, ["web-01"])
    r = cl.delete("/api/hosts/old-vm", headers=OP)
    assert r.status_code == 200, r.text
    assert r.json()["runs_kept"] == 1
    assert [x["host_id"] for x in m.store.recent_runs(host_id="old-vm")] == ["old-vm"]


def test_the_state_itself_survives(cl, monkeypatch):
    """Forgetting a host is not deleting the declaration other hosts share."""
    m = cl._mod
    _assign(cl, "old-vm")
    _assign(cl, "web-01")
    _fleet(cl, monkeypatch, ["web-01"])
    assert cl.delete("/api/hosts/old-vm", headers=OP).status_code == 200
    assert m.store.latest_state("hardening") is not None
    assert m.store.states_for("web-01") == ["hardening"]


# ---------------------------------------------------------------------------
# ...and the guards
# ---------------------------------------------------------------------------
def test_an_enrolled_host_is_refused(cl, monkeypatch):
    m = cl._mod
    _assign(cl, "web-01")
    _fleet(cl, monkeypatch, ["web-01"])
    r = cl.delete("/api/hosts/web-01", headers=OP)
    assert r.status_code == 409, r.text
    assert "still enrolled" in r.json()["detail"].lower()
    assert m.store.states_for("web-01") == ["hardening"]


def test_an_unreachable_controller_does_not_become_permission(cl, monkeypatch):
    m = cl._mod
    _assign(cl, "web-01")
    _fleet(cl, monkeypatch, [], note="could not reach the Controller (ConnectError)")
    r = cl.delete("/api/hosts/web-01", headers=OP)
    assert r.status_code == 503, r.text
    assert m.store.states_for("web-01") == ["hardening"]


def test_an_environment_is_not_a_host(cl, monkeypatch):
    m = cl._mod
    _assign(cl, "env:prod")
    _fleet(cl, monkeypatch, [])
    r = cl.delete("/api/hosts/env:prod", headers=OP)
    assert r.status_code == 400, r.text
    assert m.store.states_for("env:prod") == ["hardening"]


def test_a_read_only_role_cannot_forget_a_host(cl, monkeypatch):
    m = cl._mod
    _assign(cl, "old-vm")
    _fleet(cl, monkeypatch, [])
    assert cl.delete("/api/hosts/old-vm", headers=RO).status_code == 403
    assert m.store.states_for("old-vm") == ["hardening"]


def test_a_target_with_no_assignments_says_so(cl, monkeypatch):
    _fleet(cl, monkeypatch, [])
    assert cl.delete("/api/hosts/never-assigned", headers=OP).status_code == 404


# ---------------------------------------------------------------------------
# ...and an operator can see and clear it in the console
# ---------------------------------------------------------------------------
# The leftovers being invisible IS the fault. A route that reveals them and a
# console that still does not show them would fix nothing an operator can see.
PORT = 8887


@pytest.fixture()
def server(tmp_path):
    import json
    import threading
    import time
    import urllib.request
    import uvicorn

    os.environ.update(
        SYSIBLE_BASELINE_TRUST_GATEWAY_AUTH="1",
        SYSIBLE_SSO_SHARED_SECRET=SECRET,
        SYSIBLE_BASELINE_AGENT_TOKEN=TOKEN,
        SYSIBLE_BASELINE_DATA=str(tmp_path),
    )
    os.environ.pop("SYSIBLE_BASELINE_DB", None)
    # A FRESH backend, and the old one put back afterwards -- `backend.app`
    # stays bound on the package, so dropping it from sys.modules alone hands
    # another suite's database back. Copied from test_day_one_shows_the_way_in,
    # which learned it the hard way.
    import backend as _pkg
    _names = ("backend", "backend.env", "backend.identity", "backend.store",
              "backend.app", "backend.controller", "backend.ui")
    _attrs = ("env", "identity", "store", "app", "controller", "ui")
    _saved_mods = {n: sys.modules[n] for n in _names if n in sys.modules}
    _saved_attrs = {a: getattr(_pkg, a) for a in _attrs if hasattr(_pkg, a)}
    for n in _names:
        sys.modules.pop(n, None)
    for a in _saved_attrs:
        delattr(_pkg, a)

    m = importlib.import_module("backend.app")
    m.controller.configured = lambda: True
    m.controller.list_targets = lambda who: (
        [{"id": "web-01", "label": "web-01", "environment": "Dev",
          "kind": "agent", "address": "10.0.0.1", "online": True}], ["Dev"], None)

    srv = uvicorn.Server(uvicorn.Config(m.app, host="127.0.0.1", port=PORT,
                                        log_level="error"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.1)
    assert srv.started, "baseline did not come up"

    # Seed over HTTP: the schema is created when the app STARTS, not at import.
    base = f"http://127.0.0.1:{PORT}"

    def _post(path, body):
        req = urllib.request.Request(
            base + path, data=json.dumps(body).encode(),
            headers={**OP, "content-type": "application/json"}, method="POST")
        return urllib.request.urlopen(req, timeout=10).read()

    _post("/api/states/hardening",
          {"sls": "x:\n  test.succeed_without_changes: []\n", "source": "yaml"})
    _post("/api/assign", {"target": "old-vm", "state": "hardening"})
    try:
        yield base, m
    finally:
        srv.should_exit = True
        t.join(timeout=10)
        for n in _names:
            sys.modules.pop(n, None)
        sys.modules.update(_saved_mods)
        for a, v in _saved_attrs.items():
            setattr(_pkg, a, v)


@pytest.mark.skipif(importlib.util.find_spec("playwright") is None,
                    reason="playwright not installed")
def test_the_console_shows_the_leftover_and_can_clear_it(server):
    from playwright.sync_api import sync_playwright
    base, m = server
    chrome = os.environ.get("SYSIBLE_TEST_CHROMIUM")
    with sync_playwright() as p:
        try:
            b = p.chromium.launch(**({"executable_path": chrome} if chrome else {}))
        except Exception as e:
            pytest.skip(f"no chromium to drive ({e})")
        ctx = b.new_context(viewport={"width": 1280, "height": 1000},
                            extra_http_headers=OP)
        pg = ctx.new_page()
        errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(base + "/", wait_until="domcontentloaded")
        # The rail, not a row: the console opens on Overview, and with one
        # unmanaged host there is nothing there for "Needs attention" to list.
        pg.wait_for_selector("[data-nav=hosts]", timeout=10000)
        pg.click("[data-nav=hosts]")
        pg.wait_for_selector(".grid .r", timeout=10000)
        pg.wait_for_timeout(400)

        assert pg.get_by_text("Left over", exact=True).count() == 1, \
            "a host that is gone and still configured appears nowhere"
        assert pg.locator("[data-forget='old-vm']").count() == 1, \
            "the leftover is shown with no way to clear it"

        pg.on("dialog", lambda d: d.accept())
        pg.click("[data-forget='old-vm']")
        pg.wait_for_timeout(1200)
        assert m.store.states_for("old-vm") == [], "the assignment is still there"
        assert pg.locator("[data-forget='old-vm']").count() == 0
        assert not errs, errs
        b.close()


@pytest.mark.skipif(importlib.util.find_spec("playwright") is None,
                    reason="playwright not installed")
def test_the_console_ignores_leftovers_it_was_told_not_to_trust(server):
    """The console gates on `fleet_known` as well as the server.

    Two gates, and this is what makes the second one real rather than
    decoration: the reply is rewritten to claim leftovers while admitting the
    fleet was not read -- which is the shape of a Controller outage, and the one
    case where every assignment in a working fleet looks abandoned. A console
    that trusted the list would put a Forget button on each of them.
    """
    import json
    from playwright.sync_api import sync_playwright
    base, m = server
    chrome = os.environ.get("SYSIBLE_TEST_CHROMIUM")
    with sync_playwright() as p:
        try:
            b = p.chromium.launch(**({"executable_path": chrome} if chrome else {}))
        except Exception as e:
            pytest.skip(f"no chromium to drive ({e})")
        ctx = b.new_context(viewport={"width": 1280, "height": 1000},
                            extra_http_headers=OP)
        pg = ctx.new_page()

        def spoof(route):
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps({
                              "hosts": [], "environments": [],
                              "note": "could not reach the Controller",
                              "fleet_known": False,
                              "orphans": ["web-01", "old-vm"]}))
        pg.route("**/api/targets", spoof)

        errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(base + "/", wait_until="domcontentloaded")
        pg.wait_for_selector("[data-nav=hosts]", timeout=10000)
        pg.click("[data-nav=hosts]")
        pg.wait_for_timeout(600)
        assert pg.get_by_text("Left over", exact=True).count() == 0, \
            "the console believed a leftover list it was told was unreliable"
        assert pg.locator("[data-forget]").count() == 0
        assert not errs, errs
        b.close()


@pytest.mark.skipif(importlib.util.find_spec("playwright") is None,
                    reason="playwright not installed")
def test_the_leftovers_show_even_when_no_host_is_left(server):
    """A fleet with nothing enrolled is when there is MOST to clear.

    viewHosts returns early on an empty host list, and that return reached the
    leftovers panel for neither branch -- so a fleet whose every host had been
    decommissioned showed "The Controller has no hosts enrolled yet" and nothing
    else, with every old assignment still live and still invisible. Found by a
    mutation test passing when it should have failed.
    """
    import json
    from playwright.sync_api import sync_playwright
    base, m = server
    chrome = os.environ.get("SYSIBLE_TEST_CHROMIUM")
    with sync_playwright() as p:
        try:
            b = p.chromium.launch(**({"executable_path": chrome} if chrome else {}))
        except Exception as e:
            pytest.skip(f"no chromium to drive ({e})")
        ctx = b.new_context(viewport={"width": 1280, "height": 1000},
                            extra_http_headers=OP)
        pg = ctx.new_page()
        # A Controller that ANSWERED and has nothing enrolled -- fleet_known is
        # true, so the leftovers are trustworthy.
        pg.route("**/api/targets", lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"hosts": [], "environments": [], "note": None,
                             "fleet_known": True, "orphans": ["old-vm"]})))
        errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(base + "/", wait_until="domcontentloaded")
        pg.wait_for_selector("[data-nav=hosts]", timeout=10000)
        pg.click("[data-nav=hosts]")
        pg.wait_for_timeout(600)
        assert pg.locator("[data-forget='old-vm']").count() == 1, \
            "with no hosts enrolled, the leftovers panel never rendered"
        assert not errs, errs
        b.close()
