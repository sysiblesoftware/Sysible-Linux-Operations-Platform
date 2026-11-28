"""The Administration update button must heal the same fault the CLI does.

A checkout cut by actions/checkout keeps the CI job's token in .git/config:

    [http "https://github.com/"]
        extraheader = AUTHORIZATION: basic <base64>

That token died with the build that made the ISO, and git never falls back to
anonymous while an Authorization header is configured — so every pull on such a
host authenticates against a PUBLIC repository with a dead credential, is
refused, and then asks for a username.

The updater already knew this. git.py's status() detects it by name and prints
the command to fix it by hand, and git.py's _GIT_ENV makes sure the STATUS check
can never be stopped by a prompt. Two things were still missing, and they are
the two that matter:

  * jobs.py streams the actual `git pull` through its own Popen so it can log
    each line — and passed no env at all. So the check that only reads was
    protected and the command that does the work was not, in a container with
    no terminal to prompt on.
  * nothing repaired it. Acting on status()'s advice means working out which
    checkout is meant and getting a shell inside the updater's container.
    sysiblectl repairs it automatically now; if the UI does not, the CLI heals a
    host and the button tells the operator to go and do it themselves.

That is the fourth time this sweep that one half of a component knew something
the other half did not — and the first time both halves were in the same file.
"""
import pathlib
import subprocess
import sys

import pytest

HERE = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))

CI_HEADER = "AUTHORIZATION: basic ZGVhZC10b2tlbg=="


@pytest.fixture()
def checkout(tmp_path):
    """A repository shaped like one an ISO installed, plus the operator
    configuration that has to survive."""
    r = tmp_path / "slop"
    r.mkdir()
    def git(*a):
        return subprocess.run(["git", "-C", str(r), *a], capture_output=True, text=True)
    subprocess.run(["git", "init", "-q", str(r)], check=True)
    git("config", "user.email", "t@t"); git("config", "user.name", "t")
    (r / "a").write_text("x")
    git("add", "a"); git("commit", "-qm", "x")
    git("config", "--local", "http.https://github.com/.extraheader", CI_HEADER)
    git("config", "--local", "http.https://example.com/.extraheader", "X-Corp: 1")
    git("config", "--local", "credential.helper", "store")
    return r


def _cfg(root, key):
    return subprocess.run(["git", "-C", str(root), "config", "--local", "--get", key],
                          capture_output=True, text=True).stdout.strip()


def test_the_dead_credential_is_removed(checkout):
    import backend.git as git
    assert _cfg(checkout, "http.https://github.com/.extraheader") == CI_HEADER
    removed = git.repair_credentials(checkout)
    assert removed == ["http.https://github.com/.extraheader"], removed
    assert _cfg(checkout, "http.https://github.com/.extraheader") == "", (
        "the dead credential is still configured, so the pull will be refused "
        "and git will ask for a password it cannot be given")


def test_the_operator_keeps_their_own_configuration(checkout):
    """The half that stops this becoming a different outage."""
    import backend.git as git
    git.repair_credentials(checkout)
    assert _cfg(checkout, "http.https://example.com/.extraheader") == "X-Corp: 1", (
        "a non-Authorization extraheader was removed — only the CI shape may be")
    assert _cfg(checkout, "credential.helper") == "store", (
        "the operator's credential helper was removed")


def test_it_is_quiet_on_a_clean_checkout(checkout):
    """It runs before EVERY pull, so on an ordinary developer checkout it must
    do and report nothing."""
    import backend.git as git
    git.repair_credentials(checkout)                 # first call removes it
    assert git.repair_credentials(checkout) == [], "the second call was not a no-op"


def test_it_survives_a_directory_that_is_not_a_checkout(tmp_path):
    """The updater points at whatever root it was configured with. A path that
    is not a repository must not raise out of the update."""
    import backend.git as git
    assert git.repair_credentials(tmp_path) == []


# ---- git runs non-prompting, wherever it is called from --------------------
#
# The first version of this put an `env=` parameter on _run and passed the git
# environment at the one call site that needed it. That broke nine tests which
# stub _run with a two-argument lambda — and they were right to break: they
# document _run's contract, and the change moved it.
#
# The better design is the one those tests pushed towards. _run applies the git
# environment ITSELF, keyed on argv, so the decision lives in one place and a
# git command added later cannot forget to ask for it. That is the same class of
# bug this whole sweep kept turning up: a wrapper that exists and a call site
# that does not use it.
def test_git_run_through_the_job_helper_gets_the_non_prompting_environment():
    import backend.jobs as jobs
    src = pathlib.Path(jobs.__file__).read_text(encoding="utf-8")
    body = src[src.index("def _run("):src.index("def _run(") + 2000]
    assert "git.git_env() if argv[:1] == [\"git\"]" in body, (
        "_run does not apply the git environment to git commands:\n%s" % body[:800])


def test_anything_that_is_not_git_keeps_the_process_environment():
    """compose and the rest must inherit. Replacing their environment would
    strip the very settings an operator configured the updater with."""
    import backend.jobs as jobs
    src = pathlib.Path(jobs.__file__).read_text(encoding="utf-8")
    body = src[src.index("def _run("):src.index("def _run(") + 2000]
    assert "else None" in body, (
        "a non-git command no longer inherits the environment:\n%s" % body[:800])


def test_it_is_decided_in_one_place_not_at_each_call_site():
    """If a caller has to remember, one eventually will not."""
    import ast

    import backend.jobs as jobs
    # Parsed, not scanned by line. Two earlier versions of this were wrong: a
    # bare substring fired on the one place the env BELONGS (inside _run), and
    # a per-line scan missed it entirely, because the _run( and the env= of a
    # wrapped call land on different lines.
    tree = ast.parse(pathlib.Path(jobs.__file__).read_text(encoding="utf-8"))
    calls = [n for n in ast.walk(tree)
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
             and n.func.id == "_run"]
    assert calls, "no _run call sites found — the scan is testing nothing"
    offenders = [ast.unparse(c)[:90] for c in calls
                 if any(k.arg == "env" for k in c.keywords)]
    assert not offenders, (
        "the git environment is being passed at a call site again — put it in "
        "_run, so a second git command cannot be added without it: %s" % offenders)


def test_an_update_really_removes_the_credential_before_pulling(checkout, monkeypatch):
    """Driven through the real _update_one with the commands stubbed.

    The first version of this compared the POSITION of two strings in the
    source, and mutation walked straight through it: wrapping the repair in a
    guard that never fires leaves the text exactly where it was. What matters is
    whether the credential is gone by the time git runs, so that is what is
    measured — and the stub records the order, so "before" is observed rather
    than inferred.
    """
    import backend.jobs as jobs

    seen = []

    def fake_run(argv, cwd):
        seen.append((list(argv), _cfg(checkout, "http.https://github.com/.extraheader")))
        return 0

    monkeypatch.setattr(jobs, "_run", fake_run)
    monkeypatch.setattr(jobs, "_log", lambda *a, **k: None)
    monkeypatch.setattr(jobs, "mark", lambda *a, **k: "")
    jobs._update_one("controller", checkout, checkout / "docker-compose.yml")

    gitcalls = [(argv, cred) for argv, cred in seen if argv[:1] == ["git"]]
    assert gitcalls, "no git command ran at all: %s" % [a for a, _ in seen]
    argv, cred_at_that_moment = gitcalls[0]
    assert "pull" in argv, "the first git command was not the pull: %s" % argv
    assert cred_at_that_moment == "", (
        "the dead credential was STILL configured when git pull ran — the "
        "repair either did not run or ran after it")
    assert _cfg(checkout, "credential.helper") == "store", (
        "the update removed the operator's own credential helper")


def test_the_environment_actually_disables_prompting():
    """Built fresh on each call, not snapshotted at import — a module-level dict
    would hand git whatever the environment looked like when the updater first
    imported a module, PATH included."""
    import os

    import backend.git as git
    assert callable(git.git_env), "git_env is not callable — a snapshot is back"
    e = git.git_env()
    assert e["GIT_TERMINAL_PROMPT"] == "0"
    assert e["GIT_ASKPASS"] == ""
    assert "BatchMode=yes" in e["GIT_SSH_COMMAND"]
    # It reflects the environment NOW, which is the whole point of the change.
    os.environ["SYSIBLE_ENV_PROBE"] = "fresh"
    try:
        assert git.git_env().get("SYSIBLE_ENV_PROBE") == "fresh", (
            "git_env is a stale snapshot: a variable set after import is missing")
    finally:
        os.environ.pop("SYSIBLE_ENV_PROBE", None)


def test_the_failure_message_names_a_credential(checkout):
    """When the pull still fails, the operator reads one sentence. It used to
    offer local changes and a diverged branch — neither of which is what an
    ISO-installed host actually hits."""
    import backend.jobs as jobs
    src = pathlib.Path(jobs.__file__).read_text(encoding="utf-8")
    msg = src[src.index("git pull failed"):][:400]
    assert "credential" in msg and "public" in msg, (
        "the pull failure still never mentions a credential:\n%s" % msg)
