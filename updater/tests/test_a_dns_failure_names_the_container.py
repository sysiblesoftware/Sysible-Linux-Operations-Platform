"""An update that cannot resolve the git host must say which resolver failed.

REPORTED, with a screenshot:

    Update of Sysible Linux Operations Platform — failed
    fatal: unable to access 'https://github.com/sysiblesoftware/...':
    Could not resolve host: github.com

and, on the same machine, at a shell:

    root@sysibleworkstation:~# getent hosts github.com
    140.82.112.4    github.com

The host resolves the name. The container does not. That is not a contradiction
and it is not a network fault:

Docker does not SHARE /etc/resolv.conf with a container. It COPIES it, once,
when the container is CREATED, and the copy never changes again -- not on a
lease renewal, not when the host's file is rewritten, not when the container is
restarted. This updater is `restart: unless-stopped`, so it is created at
install time and never again. If the host's resolver list was wrong or empty in
that one moment, this container keeps that list for its whole life while every
shell on the box resolves perfectly.

The old message offered local changes, a diverged branch, or a stale credential
-- three things that are not this -- and sent the operator to check a network
that was working. git cannot help here either: it answers 128 for all four.
"""
import pytest

from backend import jobs


def test_a_resolver_failure_is_recognised():
    for line in ("fatal: unable to access 'https://github.com/x/y/': "
                 "Could not resolve host: github.com",
                 "ssh: Could not resolve hostname github.com: "
                 "Name or service not known",
                 "fatal: Temporary failure in name resolution"):
        assert jobs._looks_like_dns([line]), f"not recognised: {line!r}"


def test_the_other_git_failures_are_not_mistaken_for_it():
    """Reporting the wrong cause confidently is worse than reporting none."""
    for line in ("fatal: Not possible to fast-forward, aborting.",
                 "error: Your local changes to the following files would be overwritten",
                 "remote: Invalid username or password.",
                 "fatal: could not read Username for 'https://github.com'"):
        assert not jobs._looks_like_dns([line]), f"wrongly recognised: {line!r}"


def test_the_message_sends_the_operator_at_the_container():
    """The whole point: the fix is to recreate this container, not to go looking
    at a network that is working."""
    jobs._LAST_OUTPUT[:] = ["fatal: unable to access 'https://github.com/a/b/': "
                            "Could not resolve host: github.com"]
    ok, msg = _pull_failure()
    assert ok is False
    low = msg.lower()
    assert "container" in low, "the message does not mention the container at all"
    assert "force-recreate" in low or "recreate" in low, \
        "the message does not say to recreate the container, which is the fix"
    assert "local changes" not in low, \
        "it is still offering the generic causes, which are not this one"


def test_a_diverged_branch_is_named_as_one():
    """This used to fall through to the generic list of three maybes. It is a
    recognisable failure with a recognisable remedy, so it gets said."""
    jobs._LAST_OUTPUT[:] = ["fatal: Not possible to fast-forward, aborting."]
    ok, msg = _pull_failure()
    assert ok is False
    low = msg.lower()
    assert "fast-forward" in low or "commits that the remote does not" in low, \
        f"a diverged branch is not explained: {msg}"
    assert "recreate" not in low, \
        "a diverged branch is being blamed on the container's resolver"
    assert "not possible to fast-forward" in low, \
        "git's own words are missing -- a diagnosis is a claim, the quote is evidence"


def test_an_unrecognised_failure_quotes_git_rather_than_inventing_a_cause():
    jobs._LAST_OUTPUT[:] = ["fatal: the remote end hung up unexpectedly"]
    ok, msg = _pull_failure()
    assert ok is False
    low = msg.lower()
    assert "hung up unexpectedly" in low, \
        f"the one line that would have told the operator anything is missing: {msg}"
    assert "recreate" not in low and "fast-forward" not in low, \
        f"an unrecognised error is being given a confident wrong cause: {msg}"


def _pull_failure():
    """Drive the REAL branch: call _update_one with git forced to fail, and
    return what the operator would have been told.

    Through the function that actually runs, not a copy of its wording -- a test
    that asserts against a string it defines itself proves only that the string
    exists twice."""
    import pathlib

    import backend.jobs as J
    saved = (J._run, J.git.forget_remote, J.git.repair_credentials)
    try:
        J._run = lambda argv, cwd: 128
        J.git.forget_remote = lambda root: None
        J.git.repair_credentials = lambda root: []
        return J._update_one("slop", pathlib.Path("."), pathlib.Path("."))
    finally:
        J._run, J.git.forget_remote, J.git.repair_credentials = saved
