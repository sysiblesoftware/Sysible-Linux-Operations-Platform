"""`sysiblectl update all` sat forever at `Username for 'https://github.com':`.

Reported from a real Server, twice. The repositories are PUBLIC, so a pull needs
no credentials at all — but a tree cut by actions/checkout carries the CI job's
token in .git/config:

    [http "https://github.com/"]
        extraheader = AUTHORIZATION: basic <base64>

That token died with the build that made the ISO. git does not fall back to
anonymous while an Authorization header is configured: it sends the dead token,
GitHub answers 401, and git stops to ask for a username. On a tty that is a
prompt nothing will ever answer.

A previous round added GIT_TERMINAL_PROMPT=0, which turns the hang into a
failure — better, but still a dead end, because nothing told the operator the
checkout was carrying a credential, and the failure advice listed three checkout
problems (no upstream, local edits, detached HEAD) none of which were the cause.
That round's comment also claimed the header was "now stripped at build time,
and strippable on an installed host". Neither existed: nothing in the tree
stripped it and there was no repair verb. A comment describing a fix that was
never written is worse than no comment, because it stops the next person looking.

So the checkout is repaired before the pull, and these tests run the shipped
function against real git repositories rather than reading the script.

What must NOT be touched is half the point. An operator's own credential helper,
a token in a remote URL, a non-Authorization extraheader and anything under
--global or --system all stay exactly as they are: a host with real credentials
for a private mirror must keep working.
"""
import pathlib
import re
import shutil
import subprocess

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
CTL = REPO / "apps" / "controller" / "deploy" / "sysiblectl"
CI_HEADER = "AUTHORIZATION: basic ZGVhZC10b2tlbg=="

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def _fn_source():
    """The shipped _strip_ci_credentials, lifted so the tests exercise the real
    thing. Missing it is a failure, not a skip — silently testing nothing is how
    the previous round's claim survived."""
    src = CTL.read_text(encoding="utf-8")
    m = re.search(r"^_strip_ci_credentials\(\) \{.*?^\}", src, re.S | re.M)
    assert m, "_strip_ci_credentials() not found in %s" % CTL
    return m.group(0)


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture()
def checkout(tmp_path):
    """A repository with the shape an ISO-built one has, plus the operator
    configuration that has to survive."""
    r = tmp_path / "repo"
    r.mkdir()
    subprocess.run(["git", "init", "-q", str(r)], check=True)
    for k, v in (("user.email", "t@t"), ("user.name", "t")):
        subprocess.run(["git", "-C", str(r), "config", k, v], check=True)
    (r / "a").write_text("x")
    subprocess.run(["git", "-C", str(r), "add", "a"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(r), "commit", "-qm", "x"], check=True,
                   capture_output=True)
    cfg = [
        ("http.https://github.com/.extraheader", CI_HEADER),       # the CI residue
        ("http.https://example.com/.extraheader", "X-Corp-Trace: abc123"),
        ("credential.helper", "store"),
    ]
    for k, v in cfg:
        subprocess.run(["git", "-C", str(r), "config", "--local", k, v], check=True)
    subprocess.run(["git", "-C", str(r), "remote", "add", "origin",
                    "https://github.com/sysiblesoftware/"
                    "Sysible-Linux-Operations-Platform.git"], check=True)
    return r


def _run_strip(repo, tmp_path):
    script = tmp_path / "run.sh"
    script.write_text("_warn() { printf '%s\\n' \"$*\"; }\n"
                      + _fn_source() + "\n_strip_ci_credentials \"$1\"\n")
    r = subprocess.run(["bash", str(script), str(repo)], capture_output=True, text=True)
    assert r.returncode == 0, "the strip failed: %s %s" % (r.stdout, r.stderr)
    return r.stdout


def test_the_dead_build_credential_is_removed(checkout, tmp_path):
    """The bug. While this header is set, git never tries anonymously."""
    assert _git(checkout, "config", "--local", "--get",
                "http.https://github.com/.extraheader") == CI_HEADER
    _run_strip(checkout, tmp_path)
    assert _git(checkout, "config", "--local", "--get",
                "http.https://github.com/.extraheader") == "", (
        "the build-time credential is still configured, so the pull will be "
        "refused and git will ask for a password again")


def test_the_operator_keeps_their_own_configuration(checkout, tmp_path):
    """The half that stops this becoming a different outage. A host with real
    credentials for a private mirror must still have them afterwards."""
    _run_strip(checkout, tmp_path)
    assert _git(checkout, "config", "--local", "--get",
                "http.https://example.com/.extraheader") == "X-Corp-Trace: abc123", (
        "a non-Authorization extraheader was removed — only the CI shape may be")
    assert _git(checkout, "config", "--local", "--get",
                "credential.helper") == "store", "the credential helper was removed"
    assert "Sysible-Linux-Operations-Platform" in _git(
        checkout, "remote", "get-url", "origin"), "the remote was altered"


def test_it_says_what_it_did_and_why(checkout, tmp_path):
    """Silent repair is its own trap: the operator is watching an update that
    previously hung, and needs to know what changed on their machine."""
    out = _run_strip(checkout, tmp_path)
    assert "http.https://github.com/.extraheader" in out, (
        "the removal is silent — it names no key:\n%s" % out)
    assert "public" in out.lower(), (
        "it does not say the repositories are public, which is the fact that "
        "makes removing a credential the right move:\n%s" % out)


def test_it_is_quiet_and_harmless_on_a_clean_checkout(checkout, tmp_path):
    """It runs before EVERY pull, so on an ordinary developer checkout it must
    do and say nothing at all."""
    subprocess.run(["git", "-C", str(checkout), "config", "--local", "--unset-all",
                    "http.https://github.com/.extraheader"], check=True)
    out = _run_strip(checkout, tmp_path)
    assert out.strip() == "", "it spoke up on a clean checkout:\n%s" % out
    assert _git(checkout, "config", "--local", "--get", "credential.helper") == "store"


def test_running_it_twice_changes_nothing_more(checkout, tmp_path):
    """Idempotent: `update` is run repeatedly, often after a failure."""
    first = _run_strip(checkout, tmp_path)
    assert first.strip(), "the first run should have reported the removal"
    second = _run_strip(checkout, tmp_path)
    assert second.strip() == "", "the second run was not a no-op:\n%s" % second


def test_the_repair_runs_before_the_pull_not_after_it_fails():
    """Order matters: after a failure, the operator has already seen the hang
    or the 401 and the run is over. Structural, because the ordering is the
    thing — there is no observable difference to assert from outside."""
    src = CTL.read_text(encoding="utf-8")
    strip_at = src.index("_strip_ci_credentials \"$gr\"")
    pull_at = src.index('pull_out="$(_git -C "$gr" pull --ff-only')
    assert strip_at < pull_at, "the repair runs after the pull"


def test_the_failure_advice_mentions_a_credential_at_all():
    """When the pull still fails, the advice used to list three checkout
    problems — none of them this one. An operator looking at
    `Username for 'https://github.com':` found nothing in it that matched."""
    src = CTL.read_text(encoding="utf-8")
    block = src[src.index("Nothing new can be built until"):][:1200]
    assert "PUBLIC" in block and "credential" in block.lower(), (
        "the failure advice still never mentions a credential:\n%s" % block)


def test_both_copies_of_the_script_have_the_repair():
    """The standalone Controller checkout installs the same CLI. A host built
    from that one would keep hanging."""
    standalone = pathlib.Path("/home/user/Sysible-Controller/deploy/sysiblectl")
    if not standalone.exists():
        pytest.skip("standalone Controller checkout not present")
    other = re.search(r"^_strip_ci_credentials\(\) \{.*?^\}",
                      standalone.read_text(encoding="utf-8"), re.S | re.M)
    assert other, "the standalone copy has no _strip_ci_credentials"
    assert other.group(0) == _fn_source(), "the two copies have drifted"
