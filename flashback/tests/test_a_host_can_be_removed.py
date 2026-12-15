"""A decommissioned host can be forgotten, and its bytes reclaimed.

REPORTED: "there is no way to remove hosts from flashback".

There was not. The host list is stored history UNION the Controller's enrolled
agents, so disenrolling a machine takes it out of the second half and leaves it
in the first -- for ever, with every byte it ever captured. A fleet that has
rebuilt its VMs a few times reads as a fleet of ghosts, and the one thing this
store exists to avoid is filling a disk.

THE TWO THINGS THAT MAKE THIS SAFE, both tested before the feature itself:

  * CONTENT IS SHARED ACROSS HOSTS BY DESIGN. Ten identical Ubuntu machines
    hold one copy of every byte of /usr. Collecting on a host's own shas alone
    would delete content another host's history and restore points still name.

  * THE ENROLMENT CHECK MUST NOT INVERT WHEN THE CONTROLLER IS DOWN. Every
    failure path in controller.list_hosts returns an EMPTY list, so asking "is
    it still enrolled?" answers "no" exactly when the Controller cannot be
    reached -- and the delete that follows takes the backups of a host that is
    still in the fleet.

Also here: flashback/backend/app.py called store.audit, which does not exist.
The only delete this app had deleted the restore point and then raised
AttributeError, so the operator was told it had failed while it had not.

Run: pytest flashback/tests/test_a_host_can_be_removed.py
"""
import hashlib
import importlib
import os
import sys

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

SECRET = "s" * 32
TOKEN = "t" * 64
OP = {"x-sysible-user": "alice", "x-sysible-role": "operator", "x-sysible-auth": SECRET}
RO = {"x-sysible-user": "ozzy", "x-sysible-role": "auditor", "x-sysible-auth": SECRET}


@pytest.fixture()
def app(tmp_path, monkeypatch):
    from starlette.testclient import TestClient
    monkeypatch.setenv("SYSIBLE_FLASHBACK_TRUST_GATEWAY_AUTH", "1")
    monkeypatch.setenv("SYSIBLE_SSO_SHARED_SECRET", SECRET)
    monkeypatch.setenv("SYSIBLE_FLASHBACK_AGENT_TOKEN", TOKEN)
    monkeypatch.setenv("SYSIBLE_FLASHBACK_DATA", str(tmp_path / "db"))
    monkeypatch.delenv("SYSIBLE_FLASHBACK_DB", raising=False)
    monkeypatch.delenv("SLOP_CONTROLLER_UPSTREAM", raising=False)
    for mod in ("backend.env", "backend.identity", "backend.store",
                "backend.controller", "backend.app"):
        if mod in sys.modules:
            importlib.reload(sys.modules[mod])
    import backend.app as m
    m = importlib.reload(m)
    m.store.init_db()
    with TestClient(m.app, base_url="http://slop.lan") as c:
        yield m, c


def _fleet(m, monkeypatch, hosts, note=None, configured=True):
    """Stand in for the Controller. `configured` is the difference between a
    standalone Flashback and one whose Controller is simply not answering."""
    monkeypatch.setattr(m.controller, "configured", lambda: configured)
    monkeypatch.setattr(m.controller, "list_hosts",
                        lambda who: ([{"host_id": h, "label": h} for h in hosts],
                                     note, {"configured": True, "reason": None}))


def _capture(m, host_id, path, body: bytes):
    m.store.ingest_snapshot(host_id, host_id, [{"path": path, "content": body.decode()}])


# ---------------------------------------------------------------------------
# the fix that had to come first
# ---------------------------------------------------------------------------
def test_deleting_a_restore_point_reports_success_when_it_succeeds(app, monkeypatch):
    """store.audit does not exist; store.log_audit does. The row went, the
    operator was told it had not."""
    m, c = app
    body = b"127.0.0.1 localhost\n"
    sha = hashlib.sha256(body).hexdigest()
    pid = m.store.open_restore_point("web-01", "probe", roots="/")
    m.store.add_restore_point_entries(pid, [{"path": "/etc/hosts", "kind": "f",
        "mode": 0o644, "uid": 0, "gid": 0, "size": len(body), "sha256": sha,
        "target": ""}], host_id="web-01")
    m.store.put_blob(sha, body)
    m.store.seal_restore_point(pid, host_id="web-01")
    r = c.delete(f"/api/restore-points/{pid}", headers=OP)
    assert r.status_code == 200, r.text
    assert m.store.restore_point(pid) is None


# ---------------------------------------------------------------------------
# the feature
# ---------------------------------------------------------------------------
def test_a_host_the_controller_no_longer_knows_can_be_removed(app, monkeypatch):
    m, c = app
    _capture(m, "old-vm", "/etc/hostname", b"old-vm\n")
    assert "old-vm" in [h["host_id"] for h in m.store.list_hosts()]
    _fleet(m, monkeypatch, [])                      # disenrolled
    r = c.delete("/api/hosts/old-vm", headers=OP)
    assert r.status_code == 200, r.text
    assert r.json()["versions"] == 1, r.json()
    assert "old-vm" not in [h["host_id"] for h in m.store.list_hosts()]


def test_its_restore_points_go_with_it(app, monkeypatch):
    m, c = app
    body = b"#!/bin/sh\n"
    sha = hashlib.sha256(body).hexdigest()
    pid = m.store.open_restore_point("old-vm", "before upgrade", roots="/")
    m.store.add_restore_point_entries(pid, [{"path": "/usr/bin/x", "kind": "f",
        "mode": 0o755, "uid": 0, "gid": 0, "size": len(body), "sha256": sha,
        "target": ""}], host_id="old-vm")
    m.store.put_blob(sha, body)
    m.store.seal_restore_point(pid, host_id="old-vm")
    _fleet(m, monkeypatch, [])
    r = c.delete("/api/hosts/old-vm", headers=OP)
    assert r.status_code == 200, r.text
    assert r.json()["points"] == 1, r.json()
    assert m.store.restore_point(pid) is None
    assert m.store.list_restore_points("old-vm") == []


def test_the_bytes_are_reclaimed(app, monkeypatch):
    """The collection IS the point of removing -- this store exists to not fill
    a disk."""
    m, c = app
    _capture(m, "old-vm", "/etc/hostname", b"old-vm\n")
    before = m.store.blob_count()
    assert before > 0
    _fleet(m, monkeypatch, [])
    assert c.delete("/api/hosts/old-vm", headers=OP).status_code == 200
    assert m.store.blob_count() < before, "the content was left behind"


def test_another_hosts_shared_content_survives(app, monkeypatch):
    """Content is shared across hosts by design: ten identical machines hold one
    copy of every byte. Removing one must not gut the others."""
    m, c = app
    shared = b"root:x:0:0:root:/root:/bin/bash\n"
    _capture(m, "old-vm", "/etc/passwd", shared)
    _capture(m, "keeper", "/etc/passwd", shared)
    _fleet(m, monkeypatch, ["keeper"])
    assert c.delete("/api/hosts/old-vm", headers=OP).status_code == 200
    kept = m.store.newest_version("keeper", "/etc/passwd")
    assert kept, "the surviving host lost its version row"
    assert m.store.version_content("keeper", "/etc/passwd", kept["sha256"]) == shared, \
        "the surviving host's content was collected with the removed host's"


def test_a_restore_point_on_another_host_keeps_its_content(app, monkeypatch):
    """_gc_blobs has to ask BOTH referrers, and the one it forgot historically
    was restore points."""
    m, c = app
    shared = b"PermitRootLogin no\n"
    sha = hashlib.sha256(shared).hexdigest()
    _capture(m, "old-vm", "/etc/ssh/sshd_config", shared)
    pid = m.store.open_restore_point("keeper", "gold", roots="/")
    m.store.add_restore_point_entries(pid, [{"path": "/etc/ssh/sshd_config",
        "kind": "f", "mode": 0o600, "uid": 0, "gid": 0, "size": len(shared),
        "sha256": sha, "target": ""}], host_id="keeper")
    m.store.put_blob(sha, shared)
    m.store.seal_restore_point(pid, host_id="keeper")
    _fleet(m, monkeypatch, ["keeper"])
    assert c.delete("/api/hosts/old-vm", headers=OP).status_code == 200
    assert m.store.get_blob(sha) == shared, \
        "a sealed restore point on another host lost the bytes it names"


# ---------------------------------------------------------------------------
# ...and the guards
# ---------------------------------------------------------------------------
def test_an_enrolled_host_is_refused(app, monkeypatch):
    """Deleting an enrolled host's history leaves the host on the list and the
    backups gone -- which reads as 'the delete did not work'."""
    m, c = app
    _capture(m, "web-01", "/etc/hostname", b"web-01\n")
    _fleet(m, monkeypatch, ["web-01"])
    r = c.delete("/api/hosts/web-01", headers=OP)
    assert r.status_code == 409, r.text
    assert "still enrolled" in r.json()["detail"].lower()
    assert m.store.newest_version("web-01", "/etc/hostname"), "it deleted anyway"


def test_an_unreachable_controller_does_not_become_permission(app, monkeypatch):
    """THE INVERSION. list_hosts returns an empty list on every failure, so the
    enrolment check answers 'not enrolled' exactly when it cannot know."""
    m, c = app
    _capture(m, "web-01", "/etc/hostname", b"web-01\n")
    _fleet(m, monkeypatch, [], note="could not reach the Controller (ConnectError)")
    r = c.delete("/api/hosts/web-01", headers=OP)
    assert r.status_code == 503, r.text
    assert m.store.newest_version("web-01", "/etc/hostname"), \
        "the backups of a host that may still be enrolled were deleted"


def test_a_standalone_flashback_can_still_forget_a_host(app, monkeypatch):
    """No Controller wired at all is not a Controller that did not answer.

    The note has to be set here, because that is what the real module returns
    when it is unconfigured: unavailable_reason() reports a MISSING HTTPX, and
    httpx is needed only to import hosts. Refusing to forget a host over a
    dependency the removal does not use is a refusal with nothing behind it --
    and an empty `note` here would let this test pass with the gate deleted.
    """
    m, c = app
    _capture(m, "old-vm", "/etc/hostname", b"old-vm\n")
    _fleet(m, monkeypatch, [], configured=False,
           note="the host list needs httpx, which is not installed in this "
                "Flashback image")
    assert c.delete("/api/hosts/old-vm", headers=OP).status_code == 200


def test_a_restore_in_flight_blocks_the_removal(app, monkeypatch):
    """An agent part-way through rewriting a filesystem must not be left
    holding a manifest that no longer exists."""
    m, c = app
    body = b"x\n"
    sha = hashlib.sha256(body).hexdigest()
    pid = m.store.open_restore_point("old-vm", "p", roots="/")
    m.store.add_restore_point_entries(pid, [{"path": "/etc/x", "kind": "f",
        "mode": 0o644, "uid": 0, "gid": 0, "size": len(body), "sha256": sha,
        "target": ""}], host_id="old-vm")
    m.store.put_blob(sha, body)
    m.store.seal_restore_point(pid, host_id="old-vm")
    m.store.queue_point_restore("old-vm", pid, "alice", reboot=False)
    _fleet(m, monkeypatch, [])
    r = c.delete("/api/hosts/old-vm", headers=OP)
    assert r.status_code == 409, r.text
    assert "in progress" in r.json()["detail"]
    assert m.store.restore_point(pid) is not None


def test_a_read_only_role_cannot_remove_a_host(app, monkeypatch):
    m, c = app
    _capture(m, "old-vm", "/etc/hostname", b"old-vm\n")
    _fleet(m, monkeypatch, [])
    assert c.delete("/api/hosts/old-vm", headers=RO).status_code == 403
    assert m.store.newest_version("old-vm", "/etc/hostname")


def test_a_host_with_nothing_stored_says_so(app, monkeypatch):
    m, c = app
    _fleet(m, monkeypatch, [])
    assert c.delete("/api/hosts/never-seen", headers=OP).status_code == 404


# ---------------------------------------------------------------------------
# ...and the operator can actually reach it
# ---------------------------------------------------------------------------
# A route nobody can press is the same to an operator as a feature that does not
# exist -- which is what the report was about in the first place. These drive the
# real console in a real browser.
def _serve(tmp_path, fleet, configured, port):
    """Start the app on a port, with the Controller standing in as given."""
    import threading
    import time
    import uvicorn

    os.environ.update(
        SYSIBLE_FLASHBACK_TRUST_GATEWAY_AUTH="0",
        SYSIBLE_FLASHBACK_LOCAL_ROLE="superuser",
        SYSIBLE_FLASHBACK_DATA=str(tmp_path),
    )
    os.environ.pop("SLOP_CONTROLLER_UPSTREAM", None)
    os.environ.pop("SYSIBLE_FLASHBACK_DB", None)
    for mod in ("backend.env", "backend.identity", "backend.store",
                "backend.controller", "backend.app"):
        if mod in sys.modules:
            importlib.reload(sys.modules[mod])
    import backend.app as m
    m = importlib.reload(m)
    m.store.init_db()
    m.store.ingest_snapshot("old-vm", "old-vm", [{"path": "/etc/hostname",
                                                  "content": "old-vm\n"}])
    # Same process, so setting the attributes IS the stand-in.
    m.controller.configured = lambda: configured
    m.controller.list_hosts = lambda who: (
        [{"host_id": h, "label": h, "environment": "", "address": "",
          "online": True, "capture_capable": True} for h in fleet],
        None, {"configured": True, "reason": None})

    cfg = uvicorn.Config(m.app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(cfg)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.1)
    assert server.started, "test server did not come up"
    return m, server


def _page(fn):
    from playwright.sync_api import sync_playwright
    chrome = os.environ.get("SYSIBLE_TEST_CHROMIUM")
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(**({"executable_path": chrome} if chrome else {}))
        except Exception as e:
            pytest.skip(f"no chromium to drive ({e})")
        try:
            fn(browser.new_page())
        finally:
            browser.close()


@pytest.mark.skipif(importlib.util.find_spec("playwright") is None,
                    reason="playwright not installed")
def test_the_console_offers_forget_on_a_host_that_is_gone(tmp_path):
    m, server = _serve(tmp_path, fleet=[], configured=True, port=8801)
    try:
        def drive(pg):
            pg.goto("http://127.0.0.1:8801/", wait_until="networkidle")
            btn = pg.get_by_role("button", name="Forget this host")
            assert btn.count() == 1, "an operator has no way to remove the host"
            pg.on("dialog", lambda d: d.accept())
            btn.first.click()
            pg.wait_for_timeout(1500)
            assert m.store.list_hosts() == [], "the host is still stored"
        _page(drive)
    finally:
        server.should_exit = True


@pytest.mark.skipif(importlib.util.find_spec("playwright") is None,
                    reason="playwright not installed")
def test_the_console_does_not_offer_it_on_an_enrolled_host(tmp_path):
    """Offering it would invite deleting the backups of a live machine, and the
    server would refuse -- a button whose only outcome is an error."""
    m, server = _serve(tmp_path, fleet=["old-vm"], configured=True, port=8802)
    try:
        def drive(pg):
            pg.goto("http://127.0.0.1:8802/", wait_until="networkidle")
            assert pg.get_by_role("button", name="Forget this host").count() == 0, \
                "the console offers to forget a host that is still enrolled"
        _page(drive)
    finally:
        server.should_exit = True
