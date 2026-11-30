"""A publish with no push credentials must say so, not sit there asking.

Reported, on a public repository:

    Everything is public why is it asking for a password

It was asking because `git push` had no credential for github.com and git's
default is to prompt. The important part is what that prompt does when nothing is
attached to the process's terminal: it does not fail, it BLOCKS -- holding

    Username for 'https://github.com':

on a publish that will never finish, with no error to read.

Reading proves nothing about writing here. `git ls-remote` and `git clone --depth 1`
against a public repo both succeed with no credential at all, which is exactly why
the question is a fair one: every step the operator could see working did work.
The missing permission is only ever exercised by the push.

So the tool now runs `git push --dry-run` immediately after the clone, before a
single file is copied, and sets GIT_TERMINAL_PROMPT=0 so a missing credential is
an immediate named failure rather than a wait.
"""
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "publish-app"


# A PUBLIC REPOSITORY THIS HOST CANNOT WRITE TO. That is the reported situation
# exactly: the clone works because the repo is public, and only the push is
# refused. A local bare repo cannot stand in for it -- `git push --dry-run`
# against a file:// remote checks the connection and the refs and nothing else
# (measured: it does not even run the remote's pre-receive hook), so the one
# thing under test here, an authentication failure, cannot happen locally.
NOT_OURS = "https://github.com/octocat/Hello-World.git"


def _offline():
    try:
        subprocess.run(["git", "ls-remote", NOT_OURS, "HEAD"], capture_output=True,
                       timeout=60, check=True,
                       env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        return False
    except Exception:
        return True


needs_network = pytest.mark.skipif(_offline(), reason="no reachable github.com")


def _publish_to(tmp_path, url):
    """Drive the real tool at a repo this host may read and may not write."""
    import json
    app_dir = tmp_path / "slop"
    (app_dir / "apps" / "probe").mkdir(parents=True, exist_ok=True)
    (app_dir / "apps" / "probe" / "new-file.txt").write_text("from slop\n")
    (app_dir / "apps" / "VENDORED.json").write_text(json.dumps(
        {"apps": {"probe": {"label": "Probe", "repo": url, "branch": "master",
                            "commit": "", "compose_service": "probe",
                            "path_prefix": "/probe/"}}}, indent=2))
    (app_dir / "tools").mkdir(parents=True, exist_ok=True)
    (app_dir / "tools" / "publish-app").write_bytes(TOOL.read_bytes())
    (app_dir / "tools" / "publish-app").chmod(0o755)
    env = dict(os.environ)
    env.pop("GIT_TERMINAL_PROMPT", None)        # the tool must set it itself
    return subprocess.run(
        [sys.executable, str(app_dir / "tools" / "publish-app"), "probe", "--force"],
        cwd=app_dir, capture_output=True, text=True, timeout=180, env=env,
        stdin=subprocess.DEVNULL)


@needs_network
def test_it_refuses_instead_of_waiting_for_a_password(tmp_path):
    started = time.monotonic()
    p = _publish_to(tmp_path, NOT_OURS)
    took = time.monotonic() - started
    out = p.stdout + p.stderr
    assert p.returncode != 0, "a publish that cannot push reported success:\n" + out
    assert took < 120, (
        f"took {took:.0f}s — something is waiting on a credential prompt rather "
        "than being refused; GIT_TERMINAL_PROMPT=0 is what makes it immediate")
    assert "CANNOT PUSH" in out, out[-1500:]


@needs_network
def test_it_says_what_to_do_about_it(tmp_path):
    out = (lambda r: r.stdout + r.stderr)(_publish_to(tmp_path, NOT_OURS))
    assert "gh auth" in out, "no remedy named — the operator is told no and nothing else"
    assert re.search(r"READ", out), (
        "it must say the read worked and the write did not, or 'everything is "
        "public, why is it asking for a password' stays a fair objection")


@needs_network
def test_it_gives_up_before_changing_anything(tmp_path):
    """The old order cloned, copied, committed and only then found out, so the
    work was discarded and VENDORED.json still recorded the old commit."""
    import json
    _publish_to(tmp_path, NOT_OURS)
    doc = json.loads((tmp_path / "slop" / "apps" / "VENDORED.json").read_text())
    assert doc["apps"]["probe"]["commit"] == "", \
        "a failed publish recorded a commit as though it had succeeded"


def test_the_tool_never_lets_git_prompt():
    """Asserted on the source as well as by behaviour: the env is what makes the
    difference between a message and a hang, and it is one line to delete."""
    src = TOOL.read_text()
    assert 'GIT_TERMINAL_PROMPT' in src and '"0"' in src
    assert "env=_GIT_ENV" in src, \
        "the git environment is built but not handed to subprocess.run"
    assert src.count("env=_GIT_ENV") >= 2, \
        "at least the shared runner and the push probe must use it"


def test_the_push_is_probed_before_the_copy():
    """Order is the whole point: discovering this after committing is what made
    the failure look like a hang with no cause."""
    src = TOOL.read_text()
    probe = src.index('"--dry-run"')
    copy = src.index("_copy_tree(here, clone)")
    assert probe < copy, \
        "the push is probed after the tree is copied — the work is done and then thrown away"
