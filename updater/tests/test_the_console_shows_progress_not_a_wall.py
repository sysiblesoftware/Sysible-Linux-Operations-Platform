"""The console's update log should show what is happening, not 150 lines of CACHED.

The same report as the terminal's, one pane over:

    "Why don't I get this style output when I restart, start, update etc.
     Instead of restarting it would say updating with a progress bar"
    ... "Yes do the web console update log too"

`compose up --build` streams BuildKit's whole log into the job log. For this
platform's nine services that is about 150 lines, nearly all of them the word
CACHED, and compose's own per-container lines -- the ones that say what is
happening -- arrive underneath all of it.

Two things make this different from the terminal, and both are handled here:

  * THERE IS NO TERMINAL. Compose cannot redraw a progress block into a log
    pane, so with the build log gone a real (uncached) build would write NOTHING
    for minutes. A log that stops is how an update that is working gets reported
    as hung. The phase announces itself on a clock instead.

  * THE SELF-UPDATE RUNS IN A HELPER CONTAINER, from a fixed shell string, so it
    cannot ask Python whether the flag exists. It probes in the script. Its
    compose comes from Alpine's docker-cli-compose, and an older one handed an
    unknown flag fails the whole command -- a tidier log is not worth an update
    that cannot run.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))

import backend.detached as detached     # noqa: E402
import backend.jobs as jobs             # noqa: E402

HELP_WITH = "  --build  Build images\n  --quiet-build  Suppress the build output\n"
HELP_WITHOUT = "  --build  Build images\n"


@pytest.fixture(autouse=True)
def _fresh_probe(monkeypatch):
    """The answer is cached per process; each test asks it fresh."""
    monkeypatch.setattr(jobs, "_QUIET_BUILD", None, raising=False)
    monkeypatch.delenv("SYSIBLE_BUILD_OUTPUT", raising=False)
    yield
    jobs._QUIET_BUILD = None


def _probe(monkeypatch, help_text, calls=None):
    class R:
        stdout = help_text
        stderr = ""
        returncode = 0

    def fake(argv, **kw):
        if calls is not None:
            calls.append(list(argv))
        return R()

    monkeypatch.setattr(jobs.subprocess, "run", fake)


# ---- the probe --------------------------------------------------------------
def test_a_compose_with_the_flag_is_given_it(monkeypatch, tmp_path):
    _probe(monkeypatch, HELP_WITH)
    assert jobs._quiet_build_args(tmp_path) == ["--quiet-build"]


def test_a_compose_without_it_is_not(monkeypatch, tmp_path):
    """An older compose handed a flag it does not know fails the whole command."""
    _probe(monkeypatch, HELP_WITHOUT)
    assert jobs._quiet_build_args(tmp_path) == []


def test_a_probe_that_cannot_run_is_a_no(monkeypatch, tmp_path):
    def boom(argv, **kw):
        raise FileNotFoundError("docker")
    monkeypatch.setattr(jobs.subprocess, "run", boom)
    assert jobs._quiet_build_args(tmp_path) == []


def test_the_probe_is_asked_once(monkeypatch, tmp_path):
    calls = []
    _probe(monkeypatch, HELP_WITH, calls)
    for _ in range(4):
        jobs._quiet_build_args(tmp_path)
    assert len(calls) == 1, f"probed {len(calls)} times"


@pytest.mark.parametrize("value", ["full", "verbose", "all", "FULL"])
def test_the_whole_log_can_be_asked_for(monkeypatch, tmp_path, value):
    _probe(monkeypatch, HELP_WITH)
    monkeypatch.setenv("SYSIBLE_BUILD_OUTPUT", value)
    assert jobs._quiet_build_args(tmp_path) == []


# ---- the build step ---------------------------------------------------------
@pytest.fixture
def checkout(tmp_path):
    r = tmp_path / "slop"
    r.mkdir()
    (r / "docker-compose.yml").write_text("services: {}\n")
    subprocess.run(["git", "init", "-q", str(r)], check=True)
    for a in (["config", "user.email", "t@t"], ["config", "user.name", "t"],
              ["add", "-A"], ["commit", "-qm", "x"]):
        subprocess.run(["git", "-C", str(r), *a], capture_output=True)
    return r


def _drive(monkeypatch, checkout, rcs=None):
    """Run _update_one with _run stubbed; returns the argvs it was given."""
    seen = []
    rcs = rcs or {}

    def fake_run(argv, cwd):
        seen.append(list(argv))
        for needle, rc in rcs.items():
            if needle in " ".join(argv):
                return rc
        return 0

    monkeypatch.setattr(jobs, "_run", fake_run)
    monkeypatch.setattr(jobs, "_log", lambda *a, **k: None)
    monkeypatch.setattr(jobs, "mark", lambda *a, **k: "")
    jobs._update_one("slop", checkout, checkout / "docker-compose.yml")
    return seen


def _ups(seen):
    return [a for a in seen if "up" in a and "--build" in a]


def test_the_build_is_quiet(monkeypatch, checkout):
    _probe(monkeypatch, HELP_WITH)
    seen = _drive(monkeypatch, checkout)
    ups = _ups(seen)
    assert ups, "nothing was built: %s" % seen
    for a in ups:
        assert "--quiet-build" in a, a


def test_the_build_keeps_its_revision_stamp(monkeypatch, checkout):
    """An unstamped image is a console that cannot say which build it is."""
    _probe(monkeypatch, HELP_WITH)
    ups = _ups(_drive(monkeypatch, checkout))
    assert ups
    for a in ups:
        assert any(x.startswith("SYSIBLE_SLOP_REV=") for x in a), a


def test_a_failed_build_is_repeated_with_the_full_log(monkeypatch, checkout):
    """"see the log" is useless advice when the log has nothing in it."""
    _probe(monkeypatch, HELP_WITH)
    seen = _drive(monkeypatch, checkout, rcs={"up -d --build": 1})
    verbose = [a for a in seen if a[-1] == "build"]
    assert verbose, "the failed build was never repeated with its log: %s" % seen


def test_a_successful_build_is_not_repeated(monkeypatch, checkout):
    _probe(monkeypatch, HELP_WITH)
    seen = _drive(monkeypatch, checkout)
    assert not [a for a in seen if a[-1] == "build"], \
        "the build ran twice on a successful update"


# ---- a quiet build must not be a silent one ---------------------------------
def test_a_slow_quiet_build_keeps_saying_it_is_working(monkeypatch):
    lines = []
    monkeypatch.setattr(jobs, "_log", lambda s: lines.append(s))
    import time as _t
    with jobs._heartbeat("building images", every=0.05):
        _t.sleep(0.3)
    assert lines, "the log went silent for the whole build"
    assert any("still building images" in l for l in lines), lines
    assert any("elapsed" in l for l in lines), lines


def test_a_fast_build_says_nothing_extra(monkeypatch):
    """Nothing fires on a cached build that finishes inside the interval."""
    lines = []
    monkeypatch.setattr(jobs, "_log", lambda s: lines.append(s))
    with jobs._heartbeat("building images", every=5):
        pass
    assert lines == [], lines


def test_the_heartbeat_stops_with_the_build(monkeypatch):
    lines = []
    monkeypatch.setattr(jobs, "_log", lambda s: lines.append(s))
    import time as _t
    with jobs._heartbeat("building images", every=0.05):
        _t.sleep(0.2)
    n = len(lines)
    _t.sleep(0.3)
    assert len(lines) == n, "the heartbeat outlived the build it was reporting"


# ---- the self-update helper, which cannot ask Python ------------------------
def _run_self_update(tmp_path, help_text, env=None):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "docker").write_text(
        '#!/bin/sh\ncase " $* " in *" up --help "*) cat "$FAKE_HELP"; exit 0 ;; esac\n'
        'echo "DOCKER: $*"\n')
    (bin_dir / "git").write_text('#!/bin/sh\necho "git $*"\nexit "${FAKE_GIT_RC:-0}"\n')
    for f in ("docker", "git"):
        (bin_dir / f).chmod(0o755)
    help_file = tmp_path / "help.txt"
    help_file.write_text(help_text)
    e = {"PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
         "FAKE_HELP": str(help_file)}
    e.update(env or {})
    return subprocess.run(["sh", "-c", detached.SCRIPT_UPDATE], cwd=str(tmp_path),
                          capture_output=True, text=True, env=e, timeout=60)


def test_the_self_update_probes_and_quiets(tmp_path):
    r = _run_self_update(tmp_path, HELP_WITH)
    assert r.returncode == 0, r.stderr
    assert "DOCKER: compose up -d --build --quiet-build" in r.stdout, r.stdout


def test_the_self_update_leaves_an_older_compose_alone(tmp_path):
    """The flag would fail the whole command, so the update would not run."""
    r = _run_self_update(tmp_path, HELP_WITHOUT)
    assert r.returncode == 0, r.stderr
    assert "DOCKER: compose up -d --build\n" in r.stdout + "\n", r.stdout
    assert "--quiet-build" not in r.stdout, r.stdout


def test_the_self_update_honours_the_escape_hatch(tmp_path):
    r = _run_self_update(tmp_path, HELP_WITH, env={"SYSIBLE_BUILD_OUTPUT": "full"})
    assert r.returncode == 0, r.stderr
    assert "--quiet-build" not in r.stdout, r.stdout


def test_a_failed_pull_still_fails_the_whole_script(tmp_path):
    """set -e must survive the probe: `case` and `if` are exempt, a bare
    `cmd && VAR=x` would not have been."""
    r = _run_self_update(tmp_path, HELP_WITH, env={"FAKE_GIT_RC": "1"})
    assert r.returncode != 0, r.stdout
    assert "DOCKER:" not in r.stdout, "it built anyway after a failed pull: " + r.stdout


def test_the_self_update_repeats_a_failed_build_with_its_log(tmp_path):
    """With the log quietened, "the build failed" would otherwise reach the
    console with nothing under it to read."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "docker").write_text(
        '#!/bin/sh\ncase " $* " in *" up --help "*) cat "$FAKE_HELP"; exit 0 ;; esac\n'
        'echo "DOCKER: $*"\n'
        'case " $* " in *" --quiet-build "*) exit 1 ;; esac\nexit 0\n')
    (bin_dir / "git").write_text('#!/bin/sh\necho "git $*"\nexit 0\n')
    for f in ("docker", "git"):
        (bin_dir / f).chmod(0o755)
    help_file = tmp_path / "help.txt"
    help_file.write_text(HELP_WITH)
    r = subprocess.run(["sh", "-c", detached.SCRIPT_UPDATE], cwd=str(tmp_path),
                       capture_output=True, text=True, timeout=60,
                       env={"PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                            "FAKE_HELP": str(help_file)})
    builds = [l for l in r.stdout.splitlines() if l.startswith("DOCKER: compose up")]
    assert len(builds) == 2, "the failed build was not repeated: " + r.stdout
    assert "--quiet-build" in builds[0] and "--quiet-build" not in builds[1], builds


def test_the_self_update_does_not_build_twice_when_it_works(tmp_path):
    r = _run_self_update(tmp_path, HELP_WITH)
    builds = [l for l in r.stdout.splitlines() if l.startswith("DOCKER: compose up")]
    assert len(builds) == 1, "the build ran twice on a successful update: " + r.stdout
