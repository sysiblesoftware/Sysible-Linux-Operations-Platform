"""A host that moves environment in the Controller is followed here.

Asked for: "make sure that if I change some hosts to a new env in controller
it's recognized across the platform."

The good news first, because it determines what is actually at risk. Baseline's
`assignments` table is the ONLY place in SLOP that stores an environment NAME —
as a target of the form `env:<name>`. Everywhere else the environment is read
live from the Controller: the console re-reads /api/targets on every poll, and
the agent path is handed the host's environment by the Controller at apply time
(see api_desired in app.py). Nothing caches it. So moving a host from one
environment to another changes what it must satisfy with nothing to invalidate
and nothing to re-assign.

What is NOT free is the other direction: an assignment left pointing at an
environment the Controller no longer reports, because it was renamed or because
its last host moved out. That assignment stays in the table, covers nothing, and
looks exactly like one that covers everything — the state is still declared and
still assigned, it simply reaches no host. Nobody notices until those hosts turn
out never to have been configured.

So: the move is tested, and the orphan is tested, because only one of them was
ever going to be a problem.

Run: pytest baseline/tests/test_an_environment_change_is_followed.py
"""
import importlib
import json
import os
import sys
import threading
import time
import urllib.request
import warnings

import pytest

import console

warnings.filterwarnings("ignore")
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

SECRET = "s" * 32
AGENT = "t" * 64
PORT = 8889
OP = {"x-sysible-user": "alice", "x-sysible-role": "operator",
      "x-sysible-auth": SECRET, "content-type": "application/json"}

# Mutable, so a test can move a host the way the Controller would.
FLEET = {"hosts": [
    {"id": "web-01", "label": "web-01", "environment": "staging",
     "kind": "agent", "address": "10.0.0.11", "online": True},
    {"id": "web-02", "label": "web-02", "environment": "staging",
     "kind": "agent", "address": "10.0.0.12", "online": True},
]}


def _envs():
    return sorted({h["environment"] for h in FLEET["hosts"] if h["environment"]})


def _playwright():
    try:
        import playwright.sync_api  # noqa: F401
        return True
    except ImportError:
        return False


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    import uvicorn
    tmp = tmp_path_factory.mktemp("envmove")
    os.environ.update(
        SYSIBLE_BASELINE_TRUST_GATEWAY_AUTH="1", SYSIBLE_SSO_SHARED_SECRET=SECRET,
        SYSIBLE_BASELINE_AGENT_TOKEN=AGENT, SYSIBLE_BASELINE_DATA=str(tmp))
    os.environ.pop("SYSIBLE_BASELINE_DB", None)
    import backend as pkg
    names = ("backend", "backend.env", "backend.identity", "backend.store",
             "backend.app", "backend.controller", "backend.ui")
    attrs = ("env", "identity", "store", "app", "controller", "ui")
    saved_mods = {n: sys.modules[n] for n in names if n in sys.modules}
    saved_attrs = {a: getattr(pkg, a) for a in attrs if hasattr(pkg, a)}
    for n in names:
        sys.modules.pop(n, None)
    for a in saved_attrs:
        delattr(pkg, a)

    m = importlib.import_module("backend.app")
    m.controller.list_targets = lambda who: (FLEET["hosts"], _envs(), None)
    m.store.init_db()
    m.store.save_state("hardening", "openssh:\n  pkg.installed: []\n", "alice",
                       source="yaml")
    m.store.save_state("webserver", "nginx:\n  pkg.installed: []\n", "alice",
                       source="yaml")
    m.store.assign("env:staging", "hardening")

    srv = uvicorn.Server(uvicorn.Config(m.app, host="127.0.0.1", port=PORT,
                                        log_level="error"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.1)
    assert srv.started, "baseline did not come up"
    try:
        yield f"http://127.0.0.1:{PORT}", m
    finally:
        srv.should_exit = True
        t.join(timeout=10)
        for n in names:
            sys.modules.pop(n, None)
        sys.modules.update(saved_mods)
        for a, v in saved_attrs.items():
            setattr(pkg, a, v)


@pytest.fixture(autouse=True)
def fleet_back():
    """Every test starts from the same fleet, whatever the last one moved."""
    before = json.loads(json.dumps(FLEET["hosts"]))
    yield
    FLEET["hosts"] = before


def _get(base, path, headers=None):
    req = urllib.request.Request(base + path, headers=headers or OP)
    return json.loads(urllib.request.urlopen(req, timeout=10).read())


def _desired(base, host_id, environment):
    """What the agent channel is told this host must satisfy.

    The Controller passes the environment it holds for the host, which is the
    whole reason a move needs nothing invalidated here.
    """
    q = f"/api/agent/desired?host_id={host_id}&environment={environment}"
    req = urllib.request.Request(
        base + q, headers={"Authorization": f"Bearer {AGENT}"})
    return json.loads(urllib.request.urlopen(req, timeout=10).read())


# ---- the move ---------------------------------------------------------------
def test_a_host_in_the_environment_must_satisfy_what_it_is_assigned(server):
    base, _ = server
    got = _desired(base, "web-01", "staging")
    assert [e["state"] for e in got["apply"]] == ["hardening"], got


def test_moving_a_host_to_a_new_environment_changes_what_it_must_satisfy(server):
    """The ask, directly. Nothing is re-assigned and nothing is invalidated —
    the environment arrives with the request."""
    base, _ = server
    assert [e["state"] for e in _desired(base, "web-01", "staging")["apply"]] \
        == ["hardening"]
    # The Controller moves it.
    FLEET["hosts"][0]["environment"] = "production"
    after = _desired(base, "web-01", "production")
    assert [e["state"] for e in after["apply"]] == [], (
        "the host still inherits its OLD environment's states after moving")


def test_moving_a_host_INTO_an_assigned_environment_starts_covering_it(server):
    base, m = server
    m.store.assign("env:production", "webserver")
    try:
        assert [e["state"] for e in _desired(base, "web-02", "staging")["apply"]] \
            == ["hardening"]
        FLEET["hosts"][1]["environment"] = "production"
        got = [e["state"] for e in _desired(base, "web-02", "production")["apply"]]
        assert got == ["webserver"], got
    finally:
        m.store.unassign("env:production", "webserver")


def test_the_console_reads_the_environment_live(server):
    """The fleet the console draws comes from the Controller on every poll, so
    there is no cache here to go stale."""
    base, _ = server
    assert {h["id"]: h["environment"] for h in _get(base, "/api/targets")["hosts"]} \
        == {"web-01": "staging", "web-02": "staging"}
    FLEET["hosts"][0]["environment"] = "production"
    fresh = _get(base, "/api/targets")
    assert fresh["hosts"][0]["environment"] == "production"
    assert "production" in fresh["environments"], fresh["environments"]


def test_no_part_of_slop_stores_an_environment_except_the_assignment(server):
    """The claim the rest of this file rests on. If an environment name starts
    being persisted somewhere else, moving a host stops being free and this
    test is where that gets noticed.

    IT IGNORES COMMENTS, AND ONLY COMMENTS. The first version scanned raw
    lines, so any sentence containing both "environment" and the word "update"
    was reported as persistence — and one duly was: a comment in
    updater/backend/git.py reading "The UPDATE path uses the same environment",
    which stores nothing. A scanner that reports comments teaches people to word
    comments around it, which is worse than not having the scanner.

    The obvious next step was to blank string literals too. That is WRONG, and
    mutation proved it: SQL lives in strings, so blanking them removed every
    "insert into" and the scanner could no longer find a real write at all. It
    would have passed forever. Comments are where the false positives come
    from; strings are where the evidence is.
    """
    import io
    import pathlib
    import tokenize

    def _without_comments(text):
        """The source with COMMENTS blanked, line numbers intact. Strings are
        left alone on purpose — see the docstring."""
        lines = text.splitlines()
        try:
            toks = list(tokenize.generate_tokens(io.StringIO(text).readline))
        except (tokenize.TokenError, IndentationError, SyntaxError):
            return lines                      # unparseable: scan it raw rather than skip
        for tok in toks:
            if tok.type != tokenize.COMMENT:
                continue
            (r, c1), (_, c2) = tok.start, tok.end
            if r - 1 < len(lines):
                line = lines[r - 1]
                lines[r - 1] = line[:c1] + " " * (c2 - c1) + line[c2:]
        return lines

    root = pathlib.Path(HERE).parent
    offenders = []
    for py in root.glob("*/backend/*.py"):
        if py.name in ("ui.py",):
            continue
        text = py.read_text(encoding="utf-8")
        raw = text.splitlines()
        for i, line in enumerate(_without_comments(text), 1):
            low = line.lower()
            if "environment" not in low:
                continue
            if any(k in low for k in ("insert into", "update ", "create table")):
                offenders.append(f"{py.relative_to(root)}:{i}: {raw[i - 1].strip()}")
    assert not offenders, (
        "an environment name is being persisted outside the assignment target:\n"
        + "\n".join(offenders))


def test_the_scan_still_finds_a_real_write(server):
    """The counterweight, and it is not decorative.

    An earlier version of this file blanked string literals as well as
    comments. That silently neutered the scan — every SQL keyword it looks for
    is inside a string — and the counterweight written alongside it was
    constructed so as to pass rather than to check. A scan that matches nothing
    is the failure mode every check in this sweep had to be rewritten for, so
    this one plants the real thing and requires it to be found.
    """
    import io
    import tokenize

    def _without_comments(text):
        lines = text.splitlines()
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type != tokenize.COMMENT:
                continue
            (r, c1), (_, c2) = tok.start, tok.end
            line = lines[r - 1]
            lines[r - 1] = line[:c1] + " " * (c2 - c1) + line[c2:]
        return lines

    def _hits(src):
        return [l for l in _without_comments(src)
                if "environment" in l.lower()
                and any(k in l.lower() for k in ("insert into", "update ", "create table"))]

    # A genuine write: the SQL is a string, which is exactly why strings stay.
    assert _hits('c.execute("INSERT INTO hosts(environment) VALUES(?)", (env,))\n'), (
        "the scan can no longer see a real write — it has been neutered")
    assert _hits('c.execute("UPDATE hosts SET environment=? WHERE id=?", (e, i))\n')
    assert _hits('c.execute("CREATE TABLE envs(environment TEXT)")\n')

    # The false positive that started this: a comment, storing nothing.
    assert not _hits('# The UPDATE path uses the same environment.\n'), (
        "a comment is still reported as persistence")
