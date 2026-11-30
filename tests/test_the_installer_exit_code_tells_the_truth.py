"""install.sh must exit non-zero when something did not come up.

On the first real boot of a Server ISO, every app image build failed on DNS and
this script printed exactly what had happened:

    Finished WITH PROBLEMS — these did not come up: slop-gateway

and then exited 0. install-sysible tests that exit code and nothing else, so the
next lines of the very same log read:

    Sysible SLOP gateway is up.
      SLOP gateway is up.

Nothing was up. Had the apps unit's timeout not fired later for an unrelated
reason, install-selected-apps would have seen a clean exit, written
/etc/sysible/apps-installed and deleted the request -- recording a successful
install of nothing, with the real errors buried mid-log.

A human reads the warning text. Every caller reads $?, so $? is the part that
has to be true.
"""
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
INSTALL = ROOT / "install.sh"


def test_a_run_with_failures_exits_non_zero():
    body = INSTALL.read_text(encoding="utf-8")
    m = re.search(r'if \[ -n "\$FAILED" \]; then(.*?)\nfi', body, re.S)
    assert m, (
        "install.sh no longer has an `if [ -n \"$FAILED\" ]` block, so there is "
        "no point at which it decides whether the run went well")
    block = m.group(1)
    code = "\n".join(l for l in block.splitlines()
                     if not l.lstrip().startswith("#"))
    assert re.search(r"^\s*exit\s+[1-9]", code, re.M), (
        "install.sh reports its failures and then exits 0. Its caller believes "
        "the exit code, which is how 'Finished WITH PROBLEMS' came to be "
        "followed immediately by 'SLOP gateway is up.'\n\nBlock was:\n%s" % block)


def test_it_still_says_what_failed_as_well():
    """The exit code is for callers; the text is for the person reading it.
    Replacing the message with a bare exit would fix the caller and blind the
    operator."""
    body = INSTALL.read_text(encoding="utf-8")
    assert "Finished WITH PROBLEMS" in body, (
        "the human-readable failure summary is gone — a non-zero exit alone "
        "tells the operator nothing about which component did not come up")
