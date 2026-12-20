"""A state that never ran must say why, not blame salt-call.

REPORTED from a phone: ssh-hardening across nine hosts, the apply banner
reading "9 done - 1s" and every single state reading

    could not run   salt-call produced no output

Nine hosts cannot apply an SSH state in one second, and salt-call was never the
problem. The Controller's _dispatch_one has three paths that return empty
stdout AND stderr with the real cause in `error` -- the dispatch raised, the
agent channel refused, or the agent never answered. The Baseline apply loop
read only the two streams, so the cause was dropped and an empty string was
posted here, which this parser then described accurately and uselessly.

That sent an operator to look at Salt on nine hosts when the agent had not run
anything on any of them. Same shape as the container-DNS probe that blamed
resolvers for a full disk: a thing that could not run, reported as a specific
negative result.

Run: pytest baseline/tests/test_a_run_that_never_started_says_why.py
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import salt  # noqa: E402


def test_the_controller_s_reason_survives_instead_of_being_replaced():
    r = salt.parse_return("[controller] timed out waiting for agent")
    assert r["ok"] is False
    assert "timed out waiting for agent" in r["error"]
    assert "salt-call" not in r["error"].lower(), \
        f"it is still blaming salt-call: {r['error']!r}"


@pytest.mark.parametrize("reason", [
    "timed out waiting for agent",
    "agent is not connected",
    "sudo: a password is required",
])
def test_every_dispatch_failure_reads_as_itself(reason):
    assert salt.parse_return(f"[controller] {reason}")["error"].strip() == reason


def test_an_empty_return_no_longer_names_a_program():
    """It is still possible for salt-call to say nothing. Say what that means
    instead of naming the program, because the commonest way to arrive here was
    never salt's fault."""
    e = salt.parse_return("")["error"]
    assert "salt-call produced no output" not in e, \
        "the old wording is back, and it is the wording that misled"
    assert "nothing came back" in e


def test_a_marker_with_nothing_after_it_still_says_something():
    e = salt.parse_return("[controller]   ")["error"]
    assert e and e.strip(), "an empty reason produced an empty error"


def test_a_state_whose_own_output_mentions_the_controller_is_not_hijacked():
    """Anchored at the START of the return. A cmd.run echoing the word
    somewhere in its output is a state result, not a dispatch failure."""
    body = '{"local": {"cmd_|-x_|-x_|-run": {"result": true, "changes": {}, '\
           '"comment": "talked to [controller] fine"}}}'
    r = salt.parse_return(body)
    assert r["error"] is None, f"a real state result was read as a failure: {r}"
    assert r["ok"] is True


def test_salt_missing_is_still_its_own_answer():
    """The one case that already had a good message keeps it."""
    r = salt.parse_return("/bin/sh: 1: salt-call: not found")
    assert "Salt is not installed" in r["error"]
