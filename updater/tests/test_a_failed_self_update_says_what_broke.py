"""A failed self-update must say what git said, not just that it exited.

REPORTED with a screenshot of Administration · Software & services:

    Update of Sysible Linux Operations Platform — failed
    [Pull]----------o Build & start----------o Done
    the update exited 1 — see the log.
    [ Show log (1 line) ]

That is a process's exit status and a button. The operator knows something broke
and is sent to go and find out what, which is the console's job.

WHY THIS PATH IS THE WORSE ONE. jobs.py has read git's output for a long time:
it knows the DNS case, the local-edits case, the expired-credential case, and it
says them in sentences. But SLOP restarts as part of updating ITSELF, so a self
update cannot run in this process -- it runs in a detached helper container, and
all that comes back is `docker inspect`. So the one update an operator runs on
the platform itself got the one message with nothing in it.

Both now read the helper's log through git.explain_pull_failure, which always
carries git's own last line whether or not it recognises the cause. A recognised
cause is still an inference about a log; the quote is the evidence for it.

Run: pytest tests/test_a_failed_self_update_says_what_broke.py
"""
import time

import pytest

from backend import detached, jobs

MARK = ">>> step: pull"


def _inspect(code=1):
    now = time.strftime("%Y-%m-%dT%H:%M:%S.000000000Z", time.gmtime())
    return {"running": False, "exit_code": code, "action": "update",
            "started_at": "2026-12-04T10:00:00.000000000Z", "finished_at": now}


def _message(monkeypatch, log_lines, code=1):
    monkeypatch.setattr(detached, "_inspect", lambda: _inspect(code))
    monkeypatch.setattr(detached, "logs", lambda tail=600: list(log_lines))
    detached._status_cache = (0.0, None)      # the 3s memo would serve a stale one
    jobs._job = None
    j = jobs.current()
    assert j is not None and j["state"] == "failed", j
    return j["message"]


def test_it_no_longer_just_names_the_exit_code(monkeypatch):
    msg = _message(monkeypatch, [MARK, "fatal: Not possible to fast-forward, aborting."])
    assert msg.strip().lower() != "the update exited 1 — see the log.", \
        "this is the message that was reported"
    assert "see the log" not in msg.lower() or len(msg) > 120, \
        f"nothing was added to the exit code: {msg}"


def test_a_diverged_checkout_is_explained(monkeypatch):
    msg = _message(monkeypatch, [MARK, "fatal: Not possible to fast-forward, aborting."])
    low = msg.lower()
    assert "fast-forward" in low, f"the cause is not named: {msg}"
    assert "not possible to fast-forward" in low, "git's own words are missing"
    assert "pull" in low, "the step it died on is not named"


def test_the_dns_case_still_names_the_container(monkeypatch):
    msg = _message(monkeypatch, [
        MARK,
        "fatal: unable to access 'https://github.com/a/b/': Could not resolve host: github.com"])
    low = msg.lower()
    assert "recreate" in low, "the one instruction that fixes this is missing"
    assert "resolv.conf" in low, "the reason the host resolving fine is irrelevant"


def test_local_edits_are_named_as_edits(monkeypatch):
    msg = _message(monkeypatch, [
        MARK, "error: Your local changes to the following files would be "
              "overwritten by merge: docker-compose.yml"])
    low = msg.lower()
    assert "local edits" in low or "local changes" in low, msg
    assert "status --porcelain" in low, "it does not say how to see what they are"


def test_an_unknown_failure_is_quoted_not_guessed(monkeypatch):
    msg = _message(monkeypatch, [MARK, "fatal: the remote end hung up unexpectedly"])
    low = msg.lower()
    assert "hung up unexpectedly" in low, f"the only useful line was dropped: {msg}"
    for invented in ("recreate", "fast-forward", "credential"):
        assert invented not in low, f"invented a cause ({invented}): {msg}"


def test_a_helper_that_said_nothing_still_reads_sensibly(monkeypatch):
    # The reported card said "1 line" -- which may well have been the marker and
    # nothing else. Quoting a step marker back at the operator helps nobody.
    msg = _message(monkeypatch, [MARK])
    assert ">>> step" not in msg, f"the progress marker is being quoted as output: {msg}"
    assert "exited 1" in msg and "pull" in msg.lower(), msg


def test_a_build_failure_is_not_diagnosed_as_a_git_one(monkeypatch):
    msg = _message(monkeypatch, [MARK, ">>> step: build",
                                 "ERROR: failed to solve: process did not complete"])
    low = msg.lower()
    assert "failed to solve" in low, f"the build error was dropped: {msg}"
    assert "fast-forward" not in low and "recreate" not in low, \
        f"a build failure is being explained as a git one: {msg}"


def test_a_successful_update_is_untouched(monkeypatch):
    monkeypatch.setattr(detached, "_inspect", lambda: _inspect(0))
    monkeypatch.setattr(detached, "logs", lambda tail=600: ["Container x Started"])
    detached._status_cache = (0.0, None)
    jobs._job = None
    j = jobs.current()
    assert j["state"] == "succeeded" and "updated and restarted" in j["message"]
