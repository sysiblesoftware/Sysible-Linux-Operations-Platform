"""Two tools wrote to the Controller's repo and disagreed about what that means.

github.com/sysiblesoftware/Sysible-Controller had two publishers:

  * tools/publish-controller.py COPIES apps/controller over the target and keeps
    an allow-list of files the standalone repo legitimately owns -- its README.md
    (which carries the MIT licence pointer, where SLOP's copy has no LICENSE file
    beside it to point at), its requirements.txt (same pins, different comments)
    and deploy/sysible_ctl, which is a symlink in both.

  * tools/publish-app REPLACES the target's tracked files with apps/controller/.
    Those three would be deleted and the symlink replaced by a regular file.

So one of them was destructive to that repo. It never happened only because
publish-app refuses a target that moved since VENDORED.json last recorded it --
and publish-controller.py does not record anything, so that refusal fired after
every correct publish. An alarm that cries wolf after every success is one that
gets --force'd, and the one time it meant something it would have been.

The Controller keeps its own CI job for the same reason it keeps its own tool.
This holds the split: publish-app covers the apps that have no publisher of their
own, and says where the Controller's lives rather than silently skipping it.
"""
import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TOOL = REPO / "tools" / "publish-app"
MANIFEST = json.loads((REPO / "apps" / "VENDORED.json").read_text(encoding="utf-8"))


def _run(*args):
    return subprocess.run([sys.executable, str(TOOL), *args], cwd=REPO,
                          text=True, capture_output=True, timeout=120)


def test_the_controller_is_not_published_by_this_tool():
    src = TOOL.read_text(encoding="utf-8")
    assert "PUBLISHED_ELSEWHERE" in src, (
        "nothing stops publish-app writing to the Controller's repo, where it "
        "would delete the three files that repo legitimately owns")
    assert "publish-controller.py" in src, (
        "it withholds the Controller without saying which tool does publish it")


def test_naming_it_explicitly_is_not_a_way_around_that():
    """Skipping it only under --all would leave `publish-app controller` as a
    working path to the destructive behaviour."""
    r = _run("controller")
    assert r.returncode == 2, (r.returncode, r.stdout, r.stderr)
    out = r.stdout + r.stderr
    assert "its own tool" in out, out
    assert "publish-controller.py" in out, (
        f"it refuses without saying where to go instead:\n{out}")


def test_the_manifest_entry_stays_because_other_code_reads_it():
    """Deleting it would be the obvious fix and the wrong one: the idp, the
    updater and the visualizer all read this entry's metadata."""
    assert "controller" in MANIFEST["apps"], (
        "the Controller's manifest entry is gone; whatever reads its "
        "compose_service and path_prefix now reads nothing")
    entry = MANIFEST["apps"]["controller"]
    for field in ("label", "repo", "compose_service", "path_prefix"):
        assert field in entry, f"{field} is missing from the Controller's entry"


def test_the_apps_that_have_no_publisher_of_their_own_are_still_covered():
    """The point is not to narrow the alarm. SLEP and Connect are exactly the
    apps whose unpublished changes are invisible to every operator."""
    src = TOOL.read_text(encoding="utf-8")
    assert "publishable = [k for k in known if k not in PUBLISHED_ELSEWHERE]" in src
    r = _run("--status")
    out = r.stdout + r.stderr
    for app in ("slep", "connect"):
        assert app in out, f"--status no longer reports {app}:\n{out}"
    assert "controller:" not in out, (
        f"--status still reports the Controller, which it cannot publish:\n{out}")
