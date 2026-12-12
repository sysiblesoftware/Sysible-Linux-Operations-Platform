"""One host must not be able to touch another host's restore point.

Every write step of a capture -- manifest, blobs, seal, fail -- took the point id
from the agent's request body, while the Controller authenticated only WHICH HOST
was speaking. point_id is a small autoincrement integer, so root on any one
enrolled host could, knowing nothing but a number:

    * write entries into another host's OPEN point, with content of its own
      choosing (put_blob verifies digests, and the attacker computes the digest
      of its own bytes, so verification does not help);
    * drop files from that point;
    * seal it half-captured, so it is offered for restore as complete -- the
      "machine that never existed" seal_restore_point exists to prevent;
    * fail any capture on any host, at any time, with no preconditions.

The planted entry is written as root on the victim the next time an operator
restores it. That is cross-host compromise from a single foothold.

The READ side of this protocol was already defended and says why -- see the
Controller's agent_rp_fetch_manifest ("THE POINT MUST BE THIS HOST'S") and
agent_rp_blob ("an agent that could ask for any hash at any time could read any
file the fleet has ever captured"). This is that rule, for the write side.

host_id is REQUIRED, and empty is refused rather than skipped: an optional check
is one forgotten argument away from not being a check, which is how this got here.

Run: pytest tests/test_a_host_can_only_write_its_own_restore_point.py
"""
import hashlib
import importlib
import os
import sys

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

MINE, THEIRS = "web-01", "web-02"


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("SYSIBLE_FLASHBACK_DATA", str(tmp_path))
    monkeypatch.delenv("SYSIBLE_FLASHBACK_DB", raising=False)
    for mod in ("backend.env", "backend.store"):
        if mod in sys.modules:
            importlib.reload(sys.modules[mod])
    import backend.store as st
    st = importlib.reload(st)
    st.init_db()
    return st


def _entry(path, content=b"x"):
    return {"path": path, "kind": "f", "mode": 0o644, "uid": 0, "gid": 0,
            "size": len(content), "sha256": hashlib.sha256(content).hexdigest()}


@pytest.fixture()
def victim(store):
    """An open point belonging to web-02, mid-capture."""
    pid = store.open_restore_point(THEIRS, "nightly", roots="/etc")
    store.add_restore_point_entries(pid, [_entry("/etc/hosts")], host_id=THEIRS)
    store.put_blob(hashlib.sha256(b"x").hexdigest(), b"x")
    return pid


# ------------------------------------------------------- the attack, refused

def test_another_host_cannot_add_an_entry(store, victim):
    """The one that ends in a root-owned file on a machine never touched."""
    evil = b"root::0:0:root:/root:/bin/sh\n"
    store.put_blob(hashlib.sha256(evil).hexdigest(), evil)
    with pytest.raises(ValueError) as e:
        store.add_restore_point_entries(victim, [_entry("/etc/passwd", evil)], host_id=MINE)
    assert "another host" in str(e.value), str(e.value)
    assert [x["path"] for x in store.restore_point_entries(victim)] == ["/etc/hosts"]


def test_another_host_cannot_drop_an_entry(store, victim):
    with pytest.raises(ValueError):
        store.add_restore_point_entries(victim, [], drop=["/etc/hosts"], host_id=MINE)
    assert [x["path"] for x in store.restore_point_entries(victim)] == ["/etc/hosts"]


def test_another_host_cannot_seal_it(store, victim):
    with pytest.raises(ValueError) as e:
        store.seal_restore_point(victim, host_id=MINE)
    assert "another host" in str(e.value)
    assert store.restore_point(victim)["state"] == "open"


def test_another_host_cannot_fail_it(store, victim):
    """No preconditions at all on this one -- it was a fleet-wide denial of the
    backup system from any single compromised host."""
    with pytest.raises(ValueError) as e:
        store.fail_restore_point(victim, "not yours to stop", host_id=MINE)
    assert "another host" in str(e.value)
    assert store.restore_point(victim)["state"] == "open"


def test_a_missing_host_is_refused_not_skipped(store, victim):
    """The check must not be opt-in. Every one of these is a caller that forgot."""
    for bad in ("", "   ", None):
        with pytest.raises(ValueError) as e:
            store.seal_restore_point(victim, host_id=bad)
        assert "not supplied" in str(e.value), (bad, str(e.value))
        with pytest.raises(ValueError):
            store.fail_restore_point(victim, "x", host_id=bad)
        with pytest.raises(ValueError):
            store.add_restore_point_entries(victim, [_entry("/etc/x")], host_id=bad)
    assert store.restore_point(victim)["state"] == "open"


def test_a_point_that_does_not_exist_is_refused(store):
    with pytest.raises(ValueError) as e:
        store.seal_restore_point(999999, host_id=MINE)
    assert "no such restore point" in str(e.value)


def test_assert_point_owner_is_the_same_rule(store, victim):
    """The blob endpoint uses this one; it must not be laxer."""
    store.assert_point_owner(victim, THEIRS)                      # the owner: fine
    for bad in (MINE, "", "   "):
        with pytest.raises(ValueError):
            store.assert_point_owner(victim, bad)


def test_the_owner_is_reported_truthfully(store, victim):
    assert store.restore_point_owner(victim) == THEIRS
    assert store.restore_point_owner(999999) is None


# --------------------------------------------- and the owner still works

def test_its_own_host_can_still_complete_a_capture(store):
    pid = store.open_restore_point(MINE, "nightly", roots="/etc")
    store.add_restore_point_entries(pid, [_entry("/etc/hosts"), _entry("/etc/gone")],
                                    host_id=MINE)
    store.put_blob(hashlib.sha256(b"x").hexdigest(), b"x")
    store.add_restore_point_entries(pid, [], drop=["/etc/gone"], host_id=MINE)
    out = store.seal_restore_point(pid, host_id=MINE)
    assert out["files"] == 1
    assert store.restore_point(pid)["state"] == "sealed"
    assert [x["path"] for x in store.restore_point_entries(pid)] == ["/etc/hosts"]


def test_its_own_host_can_still_report_a_failure(store):
    pid = store.open_restore_point(MINE, "nightly", roots="/etc")
    store.add_restore_point_entries(pid, [_entry("/etc/hosts")], host_id=MINE)
    store.fail_restore_point(pid, "content refused (HTTP 400)", host_id=MINE)
    assert store.restore_point(pid)["state"] == "failed"


def test_two_hosts_capture_side_by_side_without_interfering(store):
    a = store.open_restore_point(MINE, "nightly", roots="/etc")
    b = store.open_restore_point(THEIRS, "nightly", roots="/etc")
    store.put_blob(hashlib.sha256(b"x").hexdigest(), b"x")
    store.add_restore_point_entries(a, [_entry("/etc/a")], host_id=MINE)
    store.add_restore_point_entries(b, [_entry("/etc/b")], host_id=THEIRS)
    store.seal_restore_point(a, host_id=MINE)
    store.seal_restore_point(b, host_id=THEIRS)
    assert store.restore_point(a)["state"] == "sealed"
    assert store.restore_point(b)["state"] == "sealed"
    assert [x["path"] for x in store.restore_point_entries(a)] == ["/etc/a"]
    assert [x["path"] for x in store.restore_point_entries(b)] == ["/etc/b"]
