"""Flashback can show what Flashback has been doing.

    "There are no live logs that I have in the other apps."

Flashback keeps restore points and config history for a whole fleet and used to
report nothing about its OWN work. The audit trail says what was restored and
by whom; it says nothing when a capture never happened, so a host that had
never been asked and a host that had refused looked identical from this
console. The service wrote that to stdout, which in a container is `docker
logs` — fine if you have a shell on the box, useless from a browser.

Two halves are guarded here: the endpoint (who may read it, and that an empty
ring is reported as empty rather than as a failure), and the console (that the
button exists, that it stops polling when you leave, and that the pane does not
open on the oldest line).
"""
import importlib
import os
import sys
import warnings
from pathlib import Path

import pytest

warnings.filterwarnings("ignore")
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

SECRET = "test-shared-secret"
GOOD = {"X-Sysible-Auth": SECRET, "X-Sysible-User": "admin", "X-Sysible-Role": "superuser"}
READER = {"X-Sysible-Auth": SECRET, "X-Sysible-User": "ivy", "X-Sysible-Role": "auditor"}


@pytest.fixture()
def cl(tmp_path):
    from starlette.testclient import TestClient

    os.environ.update(
        SYSIBLE_FLASHBACK_TRUST_GATEWAY_AUTH="1",
        SYSIBLE_SSO_SHARED_SECRET=SECRET,
        SYSIBLE_FLASHBACK_DATA=str(tmp_path),
    )
    for mod in ("backend.identity", "backend.store", "backend.applog", "backend.app"):
        if mod in sys.modules:
            importlib.reload(sys.modules[mod])
    import backend.app as m
    m = importlib.reload(m)
    with TestClient(m.app, base_url="http://slop.lan") as c:
        yield c


# ---- the endpoint ----------------------------------------------------------
def test_the_log_needs_the_gateways_secret(cl):
    """Not a secret itself, but it names hosts and what was asked of them."""
    assert cl.get("/api/logs").status_code == 401
    assert cl.get("/api/logs", headers={**GOOD, "X-Sysible-Auth": "no"}).status_code == 401


def test_an_auditor_may_read_it(cl):
    """Same audience as the audit trail beside it: oversight is an auditor's
    job, and the ring redacts this process's own secrets before a line is
    kept."""
    assert cl.get("/api/logs", headers=READER).status_code == 200


def test_it_says_how_much_it_is_holding(cl):
    """held/capacity/since/full, so the console can say "an empty log here is
    not the same as a quiet service" with the numbers to back it."""
    body = cl.get("/api/logs", headers=GOOD).json()
    for key in ("log", "held", "capacity", "since", "full"):
        assert key in body, body
    assert isinstance(body["log"], str)
    assert body["capacity"] >= 1


def test_what_the_service_logs_comes_back(cl):
    import logging
    logging.getLogger("sysible.flashback").info("a line only this test wrote")
    body = cl.get("/api/logs", headers=GOOD).json()
    assert "a line only this test wrote" in body["log"]
    assert body["held"] >= 1


def test_the_gateway_secret_never_reaches_the_log(cl):
    """The ring redacts the values of this process's own secrets. A log is the
    one place a credential gets pasted by accident — a stack trace, a retried
    URL, a debug line somebody left in."""
    import logging
    logging.getLogger("sysible.flashback").warning(
        "upstream refused with auth=%s", SECRET)
    body = cl.get("/api/logs", headers=GOOD).json()
    assert SECRET not in body["log"], body["log"]


def test_the_line_count_is_bounded(cl):
    """An unbounded ?lines= is a way to ask one HTTP request to build a string
    of any size."""
    assert cl.get("/api/logs?lines=0", headers=GOOD).status_code == 422
    assert cl.get("/api/logs?lines=99999", headers=GOOD).status_code == 422


# ---- the console -----------------------------------------------------------
SRC = (Path(__file__).resolve().parents[1] / "backend" / "ui.py").read_text(encoding="utf-8")


def _fn(name: str) -> str:
    i = SRC.index(name if name.endswith(")") else name + "(")
    return SRC[i:SRC.index("\n}", i) + 2]


def test_the_console_has_a_way_to_open_it():
    assert "id=logbtn" in SRC, "no Log button in the header"
    assert "id=logview" in SRC and "id=logbody" in SRC


def test_the_log_replaces_the_columns_rather_than_squeezing_into_one():
    """The four columns are already at the narrow end on a laptop. A log read
    180px wide is not read."""
    body = _fn("function showLog")
    assert "$('#wrap').hidden = on" in body, body
    assert "$('#logview').hidden = !on" in body, body


def test_leaving_the_log_stops_the_polling():
    """A five-second poll left running behind the fleet view is a request every
    five seconds for a pane nobody is looking at."""
    assert "stopLogFollow()" in _fn("function showLog")


def test_a_failure_stops_the_polling_too():
    """A red box reappearing every five seconds is not more informative than
    one red box."""
    assert "stopLogFollow()" in _fn("async function loadLog")


def test_the_pane_opens_at_the_newest_lines():
    """Newest last. Opening at the top shows the oldest thing that happened,
    which is never why the log was opened."""
    assert "pre.scrollTop = pre.scrollHeight" in _fn("async function loadLog")


def test_an_empty_log_says_what_would_fill_it():
    """Rather than a blank pane, which reads as "the log is broken"."""
    body = _fn("async function loadLog")
    assert "Nothing logged yet" in body
    assert "Capture a restore point" in body


def test_an_empty_log_is_not_mistaken_for_a_quiet_service():
    """The ring is in memory, so a restart empties it. Said on the page,
    because from outside "nothing happened" and "it restarted" are the same
    picture."""
    body = _fn("async function loadLog")
    assert "Held in memory" in body
    assert "an empty log here is not " in body
    assert "the same as a quiet service." in body


def test_the_log_can_be_copied():
    """Every log and output pane in this platform has one; a log you cannot get
    out of the browser is a log you cannot paste into a ticket."""
    assert "id=logcopy" in SRC
    assert "navigator.clipboard.writeText" in _fn("function wireLog")


def test_the_controls_are_wired_once_at_load():
    """wireLog() runs at the end of the script, not inside showLog(), so the
    first click on Refresh or Follow is not the one that does nothing."""
    assert "\nwireLog();" in SRC
