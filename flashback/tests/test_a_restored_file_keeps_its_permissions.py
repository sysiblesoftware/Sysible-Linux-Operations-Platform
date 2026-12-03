"""A restore that RECREATES a file has to get the mode from somewhere.

This store's own restore-point schema already says why, in its own words: "Mode,
uid and gid are not decoration -- a restore that writes the right bytes into
/etc/shadow with the wrong mode" is not a restore. The single-file version path
carried no mode at all, so the agent read it off the file on disk -- and when the
file was not there, which is the headline use of a config time machine, the umask
decided. Root's default umask makes 0644.

The default exclude list covers the classic secrets (/etc/shadow, gshadow, ssh
host keys, /etc/ssl/private, /etc/pki/**/private), so those are never captured
and never restored. What it does not cover, and what sits under /etc at 0600:

    /etc/NetworkManager/system-connections/*   WiFi pre-shared keys
    /etc/wireguard/*.conf                      private keys
    /etc/ppp/chap-secrets, /etc/ipsec.secrets  passwords
    /var/spool/cron/<user>                     per-user crontabs

An exclude list is a denylist of the secrets somebody remembered. The mode is
what protects everything else, so the mode has to survive the round trip.

Run: pytest flashback/tests/test_a_restored_file_keeps_its_permissions.py
"""
import importlib
import os
import sqlite3
import sys

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

TOKEN = "t" * 32
_TOUCHED = ("SYSIBLE_FLASHBACK_DATA", "SYSIBLE_FLASHBACK_DB",
            "SYSIBLE_FLASHBACK_TRUST_GATEWAY_AUTH", "SYSIBLE_SSO_SHARED_SECRET",
            "SYSIBLE_FLASHBACK_LOCAL_ROLE", "SYSIBLE_FLASHBACK_AGENT_TOKEN")
_MODULES = ("backend.env", "backend.identity", "backend.store", "backend.app")

# The schema as it stands on an install that predates the mode column.
_OLD_VERSIONS = """
CREATE TABLE versions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    host_id     TEXT NOT NULL,
    path        TEXT NOT NULL,
    sha256      TEXT NOT NULL,
    size        INTEGER NOT NULL,
    captured_at INTEGER NOT NULL
);
"""


@pytest.fixture(autouse=True)
def _leave_the_suite_as_we_found_it():
    """Restore the environment AND the reloaded modules after every test here.

    These rewrite real os.environ entries and reload the store against them,
    because the DB path is read at import. A sibling in this same directory
    records what that costs when it leaks: a fixture that set the wrong variable
    "passed on its own and failed the moment another test file ran first".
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
        for mod in _MODULES:
            if mod in sys.modules:
                try:
                    importlib.reload(sys.modules[mod])
                except Exception:  # noqa: BLE001
                    sys.modules.pop(mod, None)


def _reload(tmp_path):
    """(store, app, identity) built against a fresh data directory."""
    os.environ["SYSIBLE_FLASHBACK_DATA"] = str(tmp_path)
    os.environ.pop("SYSIBLE_FLASHBACK_DB", None)
    # Pinned rather than inherited: another file in this directory leaves gateway
    # trust on, and these modules read the live environment at import.
    os.environ["SYSIBLE_FLASHBACK_TRUST_GATEWAY_AUTH"] = "0"
    os.environ.pop("SYSIBLE_SSO_SHARED_SECRET", None)
    os.environ["SYSIBLE_FLASHBACK_LOCAL_ROLE"] = "superuser"
    for mod in _MODULES:
        if mod in sys.modules:
            importlib.reload(sys.modules[mod])
    from backend import identity as ident
    from backend import store as st
    import backend.app as app_mod
    return st, app_mod, ident


def _queued(st, path, content, mode=None, host="web-1"):
    """Ingest one file and queue a restore of it; returns the restore id."""
    f = {"path": path, "content": content}
    if mode is not None:
        f["mode"] = mode
    st.ingest_snapshot(host, host, [f])
    vs = st.list_versions(host, path)
    assert vs, "nothing was stored for %s" % path
    st.queue_restore(host, path, vs[0]["sha256"], "alice")
    pend = st.pending_restores(host)
    assert pend, "no restore was queued"
    return pend[0]["id"]


# --------------------------------------------------------------- the migration
def test_a_store_created_before_this_gains_the_mode_column(tmp_path):
    """CREATE TABLE IF NOT EXISTS does NOTHING to a table that already exists.
    Without a migration, every store in service keeps the old `versions` and the
    next snapshot fails with "no column named mode" -- config backup, broken by
    an upgrade, on every host at once."""
    st, _, _ = _reload(tmp_path)
    os.makedirs(os.path.dirname(st._DB_PATH) or ".", exist_ok=True)
    con = sqlite3.connect(st._DB_PATH)
    con.executescript(_OLD_VERSIONS)
    con.execute("INSERT INTO versions(host_id,path,sha256,size,captured_at) "
                "VALUES('web-1','/etc/hosts','deadbeef',5,1)")
    con.commit()
    assert "mode" not in {r[1] for r in con.execute("PRAGMA table_info(versions)")}, \
        "this fixture is not reproducing the pre-mode schema"
    con.close()

    st.init_db()

    con = sqlite3.connect(st._DB_PATH)
    assert "mode" in {r[1] for r in con.execute("PRAGMA table_info(versions)")}
    # And the rows that were already there read as "nothing recorded".
    assert con.execute(
        "SELECT mode FROM versions WHERE path='/etc/hosts'").fetchone()[0] == 0
    con.close()


def test_an_upgraded_store_can_still_take_a_snapshot(tmp_path):
    """The failure the migration exists to prevent, asserted directly."""
    st, _, _ = _reload(tmp_path)
    os.makedirs(os.path.dirname(st._DB_PATH) or ".", exist_ok=True)
    con = sqlite3.connect(st._DB_PATH)
    con.executescript(_OLD_VERSIONS)
    con.commit()
    con.close()
    st.init_db()
    out = st.ingest_snapshot("web-1", "web-1",
                             [{"path": "/etc/hosts", "content": "127.0.0.1\n",
                               "mode": 0o644}])
    assert out["changed"] == 1, out


def test_the_migration_is_idempotent(tmp_path):
    """init_db runs on every service start, not once."""
    st, _, _ = _reload(tmp_path)
    st.init_db()
    st.init_db()
    st.init_db()
    con = sqlite3.connect(st._DB_PATH)
    names = [r[1] for r in con.execute("PRAGMA table_info(versions)")]
    con.close()
    assert names.count("mode") == 1, names


# ------------------------------------------------------------ the round trip
def test_an_ingested_mode_comes_back_with_the_payload(tmp_path):
    st, _, _ = _reload(tmp_path)
    st.init_db()
    rid = _queued(st, "/etc/wireguard/wg0.conf", "PrivateKey = secret\n", 0o600)
    meta, content = st.restore_payload("web-1", rid)
    assert meta["mode"] == 0o600, oct(meta["mode"])
    assert content == b"PrivateKey = secret\n"


def test_a_snapshot_with_no_mode_records_nothing_rather_than_a_zero_mode(tmp_path):
    """An older agent sends no mode. That must read as "not recorded", so the
    agent falls back deliberately instead of writing mode 0."""
    st, _, _ = _reload(tmp_path)
    st.init_db()
    rid = _queued(st, "/etc/hosts", "127.0.0.1\n")
    meta, _ = st.restore_payload("web-1", rid)
    assert meta["mode"] == 0


def test_a_mode_that_is_not_an_integer_is_not_believed(tmp_path):
    """"420" is a plausible DECIMAL spelling of 0o644, and "0644" parsed as
    decimal is 0o1204. A string is ambiguous in exactly the way that matters, so
    only a real integer counts and anything else reads as not recorded."""
    st, _, _ = _reload(tmp_path)
    st.init_db()
    rid = _queued(st, "/etc/hosts", "127.0.0.1\n", "0644")
    meta, _ = st.restore_payload("web-1", rid)
    assert meta["mode"] == 0


# ------------------------------------------------------------------- the wire
@pytest.mark.parametrize("mode,want", [
    (0o600, "0600"), (0o644, "0644"), (0o440, "0440"), (0o4755, "4755"),
])
def test_the_header_is_four_octal_digits(tmp_path, mode, want):
    """Octal with a leading zero so the other end cannot read it as decimal."""
    _, app_mod, _ = _reload(tmp_path)
    assert app_mod._mode_header({"mode": mode}) == {"X-Flashback-Mode": want}


def test_there_is_no_header_at_all_when_nothing_was_recorded(tmp_path):
    """Absent, not "0000". An older Flashback sends no header either, and those
    two cases must look identical to the agent -- only they may fall back."""
    _, app_mod, _ = _reload(tmp_path)
    assert app_mod._mode_header({"mode": 0}) == {}
    assert app_mod._mode_header({}) == {}
    assert app_mod._mode_header({"mode": None}) == {}


def test_the_payload_route_puts_the_mode_on_the_wire(tmp_path, monkeypatch):
    from starlette.testclient import TestClient
    st, app_mod, ident = _reload(tmp_path)
    monkeypatch.setattr(ident, "_AGENT_TOKEN", TOKEN)
    st.init_db()
    rid = _queued(st, "/etc/wireguard/wg0.conf", "PrivateKey = secret\n", 0o600)
    c = TestClient(app_mod.app)
    r = c.get(f"/api/agent/restores/{rid}/payload", params={"host_id": "web-1"},
              headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200, r.text
    assert r.headers.get("X-Flashback-Mode") == "0600", dict(r.headers)
    assert r.headers.get("X-Flashback-Path") == "/etc/wireguard/wg0.conf"


def test_the_payload_route_omits_the_mode_when_there_is_none(tmp_path, monkeypatch):
    from starlette.testclient import TestClient
    st, app_mod, ident = _reload(tmp_path)
    monkeypatch.setattr(ident, "_AGENT_TOKEN", TOKEN)
    st.init_db()
    rid = _queued(st, "/etc/hosts", "127.0.0.1\n")
    c = TestClient(app_mod.app)
    r = c.get(f"/api/agent/restores/{rid}/payload", params={"host_id": "web-1"},
              headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200, r.text
    assert "X-Flashback-Mode" not in r.headers, dict(r.headers)
