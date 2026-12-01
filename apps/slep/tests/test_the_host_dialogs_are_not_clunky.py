"""The hypervisor dialogs, as asked for.

Four reports, all about the same two dialogs:

  * "the Prepare host and save changes UI doesn't really make sense and it's
    clunky" -- a "Prepare this host now" CHECKBOX and a separate "Prepare host"
    BUTTON were two affordances for one job, and the checkbox only rendered while
    ADDING, so on an edit the button was visible and permanently disabled with no
    password field anywhere to enable it.
  * "This error isn't resolving when I correct the IP" -- preparing sent only the
    hypervisor id, so the server read the address off the SAVED record. A
    corrected address in the form was not the address prepared.
  * "this menu should be a list and not so clunky" -- six chip buttons of
    different widths reflowed into ragged rows, with every explanation hidden in
    a title= attribute.
  * "preparing the host should show some kind of progress bar, terminal or logs
    or something" -- a blocking call that showed nothing for up to fifteen
    minutes, which is indistinguishable from a hang.

And one more, about a third place: "this should list the hypervisors" -- the
Build-infrastructure panel made every project re-type the host, user, password,
URI, network and pool that the Hypervisors page already holds.
"""
import json
import re
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "webgui" / "frontend" / "src"
VIEW = (SRC / "views" / "Hypervisors.jsx").read_text(encoding="utf-8")
INFRA = (SRC / "views" / "Infrastructure.jsx").read_text(encoding="utf-8")


def _code(src: str) -> str:
    """The source with its comments removed.

    These files explain themselves at length, and those notes QUOTE the old UI --
    "Prepare this host now" is named in the comment recording why it went away. An
    absence check against the raw text therefore passes or fails on prose rather
    than on what renders, which is the same mistake as asserting a function is
    called because its name appears in a comment above the call. Only the leading
    `//` form is stripped, so a `qemu+ssh://` inside a string survives.
    """
    out = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    return "\n".join(l for l in out.split("\n") if not l.lstrip().startswith("//"))


CODE = _code(VIEW)
INFRA_CODE = _code(INFRA)


# ---- one job per dialog -----------------------------------------------------

@pytest.mark.parametrize("gone", ["Prepare this host now", "prepPw", "prepRes",
                                  "'Prepare host'"])
def test_the_add_dialog_no_longer_prepares(gone):
    assert gone not in CODE, (
        f"{gone!r} is still in the dialog. Saving a record and preparing a host are "
        "different jobs, and keeping both here is what put a dead button on the "
        "edit form and prepared a stale address")


def test_saving_says_when_the_host_is_not_a_hypervisor_yet():
    """Preparing moved out of this dialog, which must NOT go back to recording a
    connection to something that cannot run a VM and saying nothing about it --
    the reason the in-dialog prepare was added in the first place."""
    assert "savedNote" in VIEW, "nothing is said after a save"
    assert "Make this a hypervisor" in VIEW, (
        "the save does not point anywhere, so a new host just looks finished")


# ---- a list, not chips -------------------------------------------------------

def test_every_action_carries_its_own_description():
    assert VIEW.count("desc:") >= 6, (
        "the actions have no descriptions of their own, so the explanations are "
        "back in title= attributes nobody reads")
    assert "title={title}" not in CODE


def test_the_actions_that_change_the_host_say_so():
    assert VIEW.count("CHANGES THIS HOST") >= 2, (
        "a destructive action reads identically to a read-only check")


def test_the_list_includes_testing_and_preparing():
    assert "infra/hypervisor-check" in VIEW, "Test this host is not in the menu"
    assert "infra/hypervisor-provision-stream" in VIEW, (
        "preparing still uses the blocking endpoint, so it cannot show progress")


# ---- progress ----------------------------------------------------------------

def test_preparing_shows_a_live_log():
    for needed in ("getReader()", "TextDecoder", "liveSteps", "logRef"):
        assert needed in VIEW, (
            f"{needed!r} is missing, so the output is not read as it arrives")


def test_the_log_follows_the_newest_line():
    assert "scrollTop = el.scrollHeight" in VIEW, (
        "the log does not scroll, so the step being worked on is the one off the "
        "bottom edge")


# ---- the third place ----------------------------------------------------------

def test_build_infrastructure_lists_the_saved_hypervisors():
    assert "Saved hypervisors" in INFRA and "optgroup" in INFRA, (
        "the connection selector does not offer the hosts already recorded")
    assert "saved:" in INFRA, "there is no saved-hypervisor mode to select"


def test_choosing_a_saved_host_fills_its_network_and_pool():
    """Leaving them at 'default' is how a spec ends up pointing at a network the
    host calls something else, which is the commonest apply blocker there is."""
    assert "set('network', rec.network)" in INFRA
    assert "set('pool', rec.pool)" in INFRA


def test_the_saved_record_owns_its_uri():
    assert "return rec ? (rec.uri || '') : ''" in INFRA, (
        "the URI is re-derived here instead of taken from the record, so this "
        "panel can quietly disagree with the rest of the platform")


# ---- the stream itself ---------------------------------------------------------

def test_the_stream_resolves_step_labels_server_side(client, monkeypatch):
    """A copy of the label table in JavaScript is a second source of truth that
    drifts the first time a step is added."""
    import backend.app as A
    monkeypatch.setattr(A, "_stream_on_hypervisor", lambda *a, **k: iter([
        "SYSIBLE_STEP|os|ok|debian\n",
        "Reading package lists...\n",
        "SYSIBLE_STEP|packages|failed|no network\n",
    ]))
    with client.stream("POST", "/infra/hypervisor-provision-stream",
                       json={"host": "10.0.0.5", "user": "root", "password": "x"}) as r:
        assert r.status_code == 200, r.read()[:300]
        events = [json.loads(l) for l in r.iter_lines() if l.strip()]
    steps = [e for e in events if e["type"] == "step"]
    assert [s["step"] for s in steps] == ["os", "packages"]
    assert steps[0]["label"] == "Identify the distribution", steps[0]
    assert steps[1]["label"] == "Install KVM and libvirt", steps[1]
    logs = [e for e in events if e["type"] == "log"]
    assert any("Reading package lists" in e["text"] for e in logs), (
        "ordinary output is dropped instead of becoming the log")
    end = [e for e in events if e["type"] == "end"]
    assert len(end) == 1 and end[0]["ok"] is False
    assert "Install KVM and libvirt" in end[0]["output"]


def test_a_stream_that_reports_nothing_is_not_called_success(client, monkeypatch):
    """`up -d --build` reporting success over a host that did nothing is the exact
    class of lie this codebase keeps having to undo."""
    import backend.app as A
    monkeypatch.setattr(A, "_stream_on_hypervisor",
                        lambda *a, **k: iter(["ssh: connect to host 10.0.0.5: timed out\n"]))
    with client.stream("POST", "/infra/hypervisor-provision-stream",
                       json={"host": "10.0.0.5", "user": "root", "password": "x"}) as r:
        events = [json.loads(l) for l in r.iter_lines() if l.strip()]
    end = [e for e in events if e["type"] == "end"][0]
    assert end["ok"] is False, "a host that reported no steps was called prepared"
    assert "no steps" in end["output"].lower(), end["output"]
