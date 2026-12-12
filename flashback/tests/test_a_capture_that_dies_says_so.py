"""A capture that stopped must stop saying "capturing…".

REPORTED: a whole-machine restore point sat at "capturing…" with 1216 files and
20.8 MB against it, indefinitely, on a console that offered no way to tell a
capture in flight from one abandoned an hour earlier.

It could not tell, because a restore point had exactly two states -- open and
sealed -- and every way the agent's _rp_capture can give up returned a SENTENCE
INTO ITS OWN LOG and left the point open:

    manifest refused (HTTP 413)
    content refused (HTTP 400)
    could not seal: 3 file(s) ... are missing their content

The one process that knew kept it to itself. So there is a third state now, and
the agent reports it.

And the most likely way it died is the second thing here. A manifest is written
from a walk of a LIVE machine, the content is read seconds to minutes later, and
on a managed host something under /etc changes in between often enough to be
normal. Then:

  * a CHANGED file's recorded digest is of bytes that no longer exist, and
    put_blob verifies digests -- rightly, the store is content-addressed -- so
    the upload is refused and the capture stops dead;
  * a VANISHED file is skipped by the read, so the manifest goes on naming
    content nothing can supply, and seal refuses for ever.

Neither deserves to cost a capture: the file is captured as it is now under its
real digest, or dropped from the manifest, and the point seals.

Run: pytest tests/test_a_capture_that_dies_says_so.py
"""
import hashlib
import importlib
import os
import sys

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)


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


def _entry(path, content=b"", kind="f", mode=0o644):
    sha = hashlib.sha256(content).hexdigest() if kind == "f" else ""
    return {"path": path, "kind": kind, "mode": mode, "uid": 0, "gid": 0,
            "size": len(content), "sha256": sha, "target": ""}


# ------------------------------------------------- a third state, and a reason

def test_a_dead_capture_stops_claiming_to_be_running(store):
    pid = store.open_restore_point("web-01", "nightly", roots="/etc")
    store.add_restore_point_entries(pid, [_entry("/etc/hosts", b"127.0.0.1 x")], host_id=store.restore_point_owner(pid))
    store.fail_restore_point(pid, "content refused (HTTP 400)", host_id=store.restore_point_owner(pid))
    p = store.restore_point(pid)
    assert p["state"] == "failed", p["state"]
    assert p["error"] == "content refused (HTTP 400)", p["error"]


def test_the_reason_is_kept_so_the_console_can_show_it(store):
    pid = store.open_restore_point("web-01", "nightly", roots="/etc")
    store.fail_restore_point(pid, "could not seal: 3 file(s) are missing their content", host_id=store.restore_point_owner(pid))
    assert "missing their content" in store.list_restore_points("web-01")[0]["error"]


def test_a_capture_that_said_nothing_still_gets_a_reason(store):
    pid = store.open_restore_point("web-01", "nightly", roots="/etc")
    store.fail_restore_point(pid, "", host_id=store.restore_point_owner(pid))
    assert store.restore_point(pid)["error"], "a failure with no words is still a failure"


def test_a_failed_point_is_never_offered_for_restore(store):
    pid = store.open_restore_point("web-01", "nightly", roots="/etc")
    store.add_restore_point_entries(pid, [_entry("/etc/hosts", b"x")], host_id=store.restore_point_owner(pid))
    store.put_blob(hashlib.sha256(b"x").hexdigest(), b"x")
    store.fail_restore_point(pid, "stopped", host_id=store.restore_point_owner(pid))
    assert [p["id"] for p in store.list_restore_points("web-01", sealed_only=True)] == []


def test_a_sealed_point_cannot_be_taken_away_by_a_late_failure(store):
    """A capture that finished is a machine someone can go back to. A stray
    report afterwards must not remove that."""
    pid = store.open_restore_point("web-01", "nightly", roots="/etc")
    store.add_restore_point_entries(pid, [_entry("/etc/hosts", b"x")], host_id=store.restore_point_owner(pid))
    store.put_blob(hashlib.sha256(b"x").hexdigest(), b"x")
    store.seal_restore_point(pid, host_id=store.restore_point_owner(pid))
    with pytest.raises(ValueError):
        store.fail_restore_point(pid, "too late", host_id=store.restore_point_owner(pid))
    assert store.restore_point(pid)["state"] == "sealed"


def test_failing_an_unknown_point_is_refused(store):
    """With a host supplied, so this still tests the UNKNOWN point rather than
    passing on the missing-owner refusal that now comes first."""
    with pytest.raises(ValueError) as e:
        store.fail_restore_point(999999, "nope", host_id="web-01")
    assert "no such restore point" in str(e.value)


# ------------------------------------------- a machine that moved while captured

def test_a_file_that_changed_mid_capture_does_not_cost_the_capture(store):
    """The walk recorded OLD; by upload time the file is NEW. Its entry is
    corrected to the real digest and the point seals."""
    pid = store.open_restore_point("web-01", "nightly", roots="/etc")
    store.add_restore_point_entries(pid, [_entry("/etc/hosts", b"OLD")], host_id=store.restore_point_owner(pid))
    new_sha = hashlib.sha256(b"NEW").hexdigest()
    store.put_blob(new_sha, b"NEW")
    store.add_restore_point_entries(pid, [_entry("/etc/hosts", b"NEW")], host_id=store.restore_point_owner(pid))
    out = store.seal_restore_point(pid, host_id=store.restore_point_owner(pid))
    assert out["files"] == 1
    assert store.restore_point(pid)["state"] == "sealed"
    held = {e["path"]: e["sha256"] for e in store.restore_point_entries(pid)}
    assert held["/etc/hosts"] == new_sha


def test_a_file_that_vanished_mid_capture_does_not_cost_the_capture(store):
    pid = store.open_restore_point("web-01", "nightly", roots="/etc")
    store.add_restore_point_entries(pid, [_entry("/etc/hosts", b"x"),
                                          _entry("/etc/gone.tmp", b"bye")], host_id=store.restore_point_owner(pid))
    store.put_blob(hashlib.sha256(b"x").hexdigest(), b"x")
    with pytest.raises(ValueError):
        store.seal_restore_point(pid, host_id=store.restore_point_owner(pid))          # the old dead end
    r = store.add_restore_point_entries(pid, [], drop=["/etc/gone.tmp"], host_id=store.restore_point_owner(pid))
    assert r["dropped"] == 1
    store.seal_restore_point(pid, host_id=store.restore_point_owner(pid))
    assert [e["path"] for e in store.restore_point_entries(pid)] == ["/etc/hosts"]


def test_dropping_touches_only_the_paths_named(store):
    pid = store.open_restore_point("web-01", "nightly", roots="/etc")
    store.add_restore_point_entries(pid, [_entry("/etc/a", b"a"), _entry("/etc/b", b"b"),
                                          _entry("/etc/ab", b"c")], host_id=store.restore_point_owner(pid))
    store.add_restore_point_entries(pid, [], drop=["/etc/a"], host_id=store.restore_point_owner(pid))
    assert sorted(e["path"] for e in store.restore_point_entries(pid)) == \
        ["/etc/ab", "/etc/b"]


def test_dropping_nothing_drops_nothing(store):
    pid = store.open_restore_point("web-01", "nightly", roots="/etc")
    store.add_restore_point_entries(pid, [_entry("/etc/a", b"a")], host_id=store.restore_point_owner(pid))
    for empty in (None, [], [""], ["  "]):
        store.add_restore_point_entries(pid, [], drop=empty, host_id=store.restore_point_owner(pid))
    assert [e["path"] for e in store.restore_point_entries(pid)] == ["/etc/a"]


# ------------------------------------------------------------ the upgrade path

def test_a_store_made_before_this_gains_the_column(tmp_path, monkeypatch):
    """CREATE TABLE IF NOT EXISTS does nothing to a table that exists, so every
    store already in service would keep the two-state schema and fail the
    UPDATE. Same migration path the `versions.mode` column needed."""
    monkeypatch.setenv("SYSIBLE_FLASHBACK_DATA", str(tmp_path))
    monkeypatch.delenv("SYSIBLE_FLASHBACK_DB", raising=False)
    for mod in ("backend.env", "backend.store"):
        if mod in sys.modules:
            importlib.reload(sys.modules[mod])
    import backend.store as st
    st = importlib.reload(st)
    st.init_db()
    # Rebuild restore_points WITHOUT `error`, as an older store has it.
    with st._LOCK, st._db() as c:
        c.execute("DROP TABLE restore_points")
        c.execute("CREATE TABLE restore_points (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                  "host_id TEXT NOT NULL, label TEXT NOT NULL DEFAULT '',"
                  "roots TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '',"
                  "state TEXT NOT NULL DEFAULT 'open', created_at INTEGER NOT NULL,"
                  "sealed_at INTEGER)")
        assert "error" not in {r["name"] for r in
                               c.execute("PRAGMA table_info(restore_points)")}
    st.init_db()                                   # the migration
    pid = st.open_restore_point("web-01", "nightly", roots="/etc")
    st.fail_restore_point(pid, "content refused (HTTP 400)", host_id=st.restore_point_owner(pid))
    assert st.restore_point(pid)["error"] == "content refused (HTTP 400)"
