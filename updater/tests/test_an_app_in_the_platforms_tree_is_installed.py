"""An app built from the platform's own tree is installed, not missing.

REPORTED, with a screenshot of Administration - Software & services on a host
where every service was up:

    Sysible Linux Operations Platform        Up to date
                                             at 34fec3a
                                             not installed on this host: Sysible
                                             Controller, Sysible Linux
                                             Engineering Platform, Sysible
                                             Connect
    Services (9) - all running
      Controller             Running  Up 35 minutes (healthy)
      Engineering Platform   Running  Up 35 minutes (healthy)
      Connect                Running  Up 35 minutes (healthy)
      ...

One row saying three apps are not installed, directly above its own cards saying
all three are running and healthy. "The architecture is very wrong on this."

It is one rule, not the architecture. On an integrated host those three have no
checkout of THEIR OWN -- their source is apps/<key> inside the platform's
checkout, which is the whole point of the layout -- and the scan that decides
what is behind, blocked or missing still walked all four keys, where a missing
checkout had meant "not installed" since the days when each product had a row of
its own to say it in. The one-row refactor moved the display and left the scan.

The row loop even guards this with is_vendored. That guard is dead: row_keys()
returns ["slop"], so the three never reach it.

What must stay true is the SPLIT host, where the three are cloned separately and
a genuinely absent one still has to be named -- a half-installed platform that
merely shows fewer services looks exactly like a complete one.
"""
import importlib
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))

SECRET = "updater-shared-secret"


def _hdrs():
    return {"X-Sysible-Auth": SECRET, "X-Sysible-User": "alice",
            "X-Sysible-Role": "superuser"}


def _repo(path: Path, remote: Path | None = None) -> Path:
    """A real checkout. FIXED dates, for the reason test_updater.py writes down:
    the "clone" is built with init+fetch, so local and upstream are the same SHA
    only while both land in the same second -- otherwise the checkout reads one
    commit behind and "up to date" fails about one run in ten."""
    path.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e",
           "GIT_AUTHOR_DATE": "2020-01-01T00:00:00+0000",
           "GIT_COMMITTER_DATE": "2020-01-01T00:00:00+0000"}
    (path / "docker-compose.yml").write_text("services: {}\n")
    for a in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-qm", "init"]):
        subprocess.run(["git", "-C", str(path), *a], capture_output=True, env=env)
    if remote is not None:
        for a in (["remote", "add", "origin", str(remote)], ["fetch", "-q", "origin"],
                  ["branch", "--set-upstream-to=origin/main", "main"]):
            subprocess.run(["git", "-C", str(path), *a], capture_output=True, env=env)
    return path


def _reload(src: Path):
    from backend import apps as apps_mod
    importlib.reload(apps_mod)
    from backend import git as git_mod, jobs as jobs_mod
    importlib.reload(git_mod)
    importlib.reload(jobs_mod)
    from backend import app as app_mod
    return importlib.reload(app_mod), apps_mod


@pytest.fixture
def integrated(tmp_path, monkeypatch):
    """The layout an integrated host actually has: ONE checkout, with the three
    apps inside it as apps/<key>, and no separate clone of any of them."""
    monkeypatch.setenv("SYSIBLE_SSO_SHARED_SECRET", SECRET)
    src = tmp_path / "src"
    monkeypatch.setenv("SYSIBLE_SRC_DIR", str(src))
    app_mod, apps_mod = _reload(src)
    upstream = _repo(tmp_path / "upstream")
    slop = _repo(src / apps_mod.ALLOWLIST["slop"][1], remote=upstream)
    for key in apps_mod.VENDORED_KEYS:
        (slop / apps_mod.VENDOR_SUBDIR / key).mkdir(parents=True, exist_ok=True)
    return app_mod, apps_mod, tmp_path


@pytest.fixture
def split(tmp_path, monkeypatch):
    """The other layout: separate clones, and SLEP not cloned at all."""
    monkeypatch.setenv("SYSIBLE_SSO_SHARED_SECRET", SECRET)
    src = tmp_path / "src"
    monkeypatch.setenv("SYSIBLE_SRC_DIR", str(src))
    app_mod, apps_mod = _reload(src)
    upstream = _repo(tmp_path / "upstream")
    _repo(src / apps_mod.ALLOWLIST["slop"][1], remote=upstream)
    _repo(src / apps_mod.ALLOWLIST["controller"][1], remote=upstream)
    return app_mod, apps_mod, tmp_path


def _row(app_mod):
    d = TestClient(app_mod.app).get("/api/status", headers=_hdrs()).json()
    rows = {a["key"]: a for a in d["apps"]}
    assert set(rows) == {"slop"}, rows
    return rows["slop"]


# ---- the reported screen ----------------------------------------------------
def test_the_platforms_own_apps_are_not_called_missing(integrated):
    row = _row(integrated[0])
    assert row["missing"] == [], \
        "apps built from the platform's own tree were reported missing: " + str(row["missing"])


def test_the_row_does_not_say_they_are_not_installed(integrated):
    row = _row(integrated[0])
    assert "not installed on this host" not in (row.get("reason") or ""), row["reason"]


@pytest.mark.parametrize("key", ["controller", "slep", "connect"])
def test_each_of_the_three_by_name(integrated, key):
    """Named one at a time: the report listed all three, and a fix that cleared
    two of them would read as fixed from the screenshot."""
    app_mod, apps_mod, _ = integrated
    row = _row(app_mod)
    assert key not in row["missing"], row["missing"]
    assert apps_mod.label(key) not in (row.get("reason") or ""), row["reason"]


def test_they_are_not_counted_as_unchecked_either(integrated):
    """The next bucket along. A vendored app has no upstream of its own, so
    "could not check for updates: Controller, SLEP, Connect" is the same
    sentence wearing a different hat."""
    row = _row(integrated[0])
    assert row["unchecked"] == [], row["unchecked"]
    assert "could not check" not in (row.get("reason") or ""), row["reason"]


def test_the_platform_itself_still_reports(integrated):
    """The row is still the platform's: it has a checkout, and that checkout's
    state is what the row is for."""
    row = _row(integrated[0])
    assert row["installed"] is True
    assert row["checked"] is True


# ---- and the layout where "not installed" is the truth ----------------------
def test_a_genuinely_absent_product_is_still_named(split):
    """SLEP is neither cloned nor in the platform's tree here. Silence would
    make a half-installed platform look like a complete one."""
    app_mod, apps_mod, _ = split
    row = _row(app_mod)
    assert "slep" in row["missing"], row["missing"]
    assert "not installed on this host" in (row.get("reason") or ""), row["reason"]
    assert apps_mod.label("slep") in row["reason"], row["reason"]


def test_a_separately_cloned_product_is_not_missing(split):
    row = _row(split[0])
    assert "controller" not in row["missing"], row["missing"]
