"""install.sh's repo URLs are not just addresses -- they name directories.

    dirname_for() { basename "$1"; }

So `clone_one "$SLEP_REPO"` lands in /opt/sysible-src/<the URL's last
component>, and four other places then expect that exact name:
updater/backend/apps.py's ALLOWLIST (which is how the in-app updater finds a
checkout at all), docs/INTEGRATED.md's worked example, and two tests.

THIS NEARLY CAUGHT SOMEBODY. GitHub reports, on every push:

    remote: This repository moved. Please use the new location:
    remote:   https://github.com/sysiblesoftware/Sysible-Linux-Engineering-Platform.git

The repository really was renamed, so correcting install.sh to the capitalised
name reads like tidying up -- and it would move the checkout to
/opt/sysible-src/Sysible-Linux-Engineering-Platform, where the updater would
stop finding it. GitHub resolves either spelling, which is exactly why the
lowercase URL is safe to keep and why the breakage would appear nowhere near
the change that caused it.

The same is already true of the Controller: install.sh says
sysible-controller while the repository is Sysible-Controller, deliberately.

So the rule is not "use the canonical name" -- it is "the URL's last component
is the directory name, and the tree agrees on it". apps/VENDORED.json is free
to use the canonical spelling, because publish-app clones into a temp directory
called `repo` and the URL names nothing on a host.

Run: pytest tests/test_a_repo_url_decides_a_directory_name.py
"""
import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "install.sh"

# install.sh variable -> ALLOWLIST key
REPO_VARS = {"CTL_REPO": "controller", "SLEP_REPO": "slep", "CONNECT_REPO": "connect"}


def _urls():
    code = INSTALL.read_text(encoding="utf-8")
    out = {}
    for var in REPO_VARS:
        m = re.search(rf'^{var}="([^"]+)"', code, re.M)
        assert m, f"{var} is gone from install.sh -- check this test still applies"
        out[var] = m.group(1)
    return out


def _allowlist():
    """Read the table rather than import it: updater/ pulls in its own deps."""
    src = (ROOT / "updater" / "backend" / "apps.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        targets = getattr(node, "targets", []) or [getattr(node, "target", None)]
        if any(getattr(t, "id", "") == "ALLOWLIST" for t in targets if t):
            return {ast.literal_eval(k): ast.literal_eval(v)
                    for k, v in zip(node.value.keys, node.value.values)}
    raise AssertionError("ALLOWLIST is gone from updater/backend/apps.py")


def test_each_clone_url_names_the_directory_the_updater_looks_in():
    allow = _allowlist()
    wrong = []
    for var, key in REPO_VARS.items():
        url = _urls()[var]
        basename = url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
        expected = allow[key][1]
        if basename != expected:
            wrong.append(f"{var}={url} clones to {basename!r}, but the updater "
                         f"looks in {expected!r}")
    assert not wrong, (
        "install.sh clones into a directory nothing else expects, so the in-app "
        f"updater will not find the checkout: {wrong}")


def test_the_documented_path_uses_that_same_name():
    doc = (ROOT / "docs" / "INTEGRATED.md").read_text(encoding="utf-8")
    expected = _allowlist()["slep"][1]
    assert f"/opt/sysible-src/{expected}" in doc, (
        "docs/INTEGRATED.md gives a path the installer does not produce")


def test_the_publish_manifest_is_free_to_use_the_canonical_spelling():
    """Stated so the two are not 'made consistent' by changing the wrong one."""
    import json
    man = json.loads((ROOT / "apps" / "VENDORED.json").read_text(encoding="utf-8"))
    for key, app in man["apps"].items():
        assert app["repo"].startswith("https://github.com/sysiblesoftware/"), app["repo"]
    # and the thing that makes it free: nothing derives a host path from it
    tool = (ROOT / "tools" / "publish-app").read_text(encoding="utf-8")
    assert 'prefix=f"publish-{key}-"' in tool and '"repo"' in tool, (
        "publish-app no longer clones into a fixed temp directory, so its URLs "
        "may now decide a directory name too -- re-check this file's premise")
