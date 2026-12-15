"""Granting a role in three apps should be one submit, not three.

ASKED FOR: "I should be able to pick 2 or 3 here not just every or 1."

The Access page offered a single <select>: "every app", or exactly one. So
"Admin of the Controller and SLEP but not of Flashback" -- the example the RBAC
overhaul was built for in the first place -- was three trips through the form,
each one re-picking the subject, the organization and the role.

The storage never needed that. `grants` has always been one row per
(subject, organization, app, role), and set_grant has always written one row.
Only the form and the route insisted on one app at a time.

The checkboxes replacing that <select> keep the field name `app`, so a client
posting a single value still works -- it arrives as a one-item list.

Three rules carry the risk, and each has its own test below:

  * nothing ticked is an ERROR, never "every app". A checkbox group posts
    nothing when nothing is ticked, and reading that as the widest grant on the
    page would hand out wildcard access to somebody who submitted an empty form;
  * "every app" absorbs the individual ticks, because one submit carries one
    role and a '*' row already matches every app at that role;
  * a bad app name writes NOTHING. set_grant opens a connection per call, so a
    partial write is possible and the administrator cannot tell from the error
    which half of the list happened.

Run: pytest idp/tests/
"""
import importlib
import os
import sys
import warnings

import pytest

warnings.filterwarnings("ignore")
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

ADMIN_PW = "adminpassword123"
HDR = {"origin": "http://slop.lan"}


@pytest.fixture()
def idp(tmp_path):
    from starlette.testclient import TestClient
    os.environ.update(
        SLOP_DATA_DIR=str(tmp_path),
        SLOP_DB_PATH=str(tmp_path / "idp.db"),
        SLOP_ADMIN_USER="admin",
        SLOP_ADMIN_PASSWORD=ADMIN_PW,
        SLOP_ADMIN_FORCE_CHANGE="0",
        SLOP_ALLOW_INSECURE_COOKIE="1",
    )
    import app as m
    m = importlib.reload(m)
    with TestClient(m.app, base_url="http://slop.lan") as c:
        yield c, m


def _tok(c):
    c.get("/login", follow_redirects=False)
    return c.cookies.get("sysible_csrf")


def _login(c):
    return c.post("/login", data={"username": "admin", "password": ADMIN_PW,
                                  "csrf": _tok(c)}, headers=HDR,
                  follow_redirects=False)


def _grant(c, **data):
    """POST the grant form. `app` may be a list; httpx repeats the field."""
    data.setdefault("role", "superuser")
    data["csrf"] = c.cookies.get("sysible_csrf")
    return c.post("/admin/access/grants", data=data, headers=HDR,
                  follow_redirects=True)


def _apps_granted(m, subject="dana"):
    return sorted(g["app"] for g in m.list_grants() if g["subject"] == subject)


@pytest.fixture()
def ready(idp):
    c, m = idp
    _login(c)
    m._upsert_user("dana", "password12345", "operator", must_change=False)
    return c, m


# -------------------------------------------------------------- several apps

def test_two_apps_in_one_submit(ready):
    c, m = ready
    _grant(c, subject="dana", app=["controller", "slep"])

    assert _apps_granted(m) == ["controller", "slep"]
    assert m.effective_role("dana", "controller") == "superuser"
    assert m.effective_role("dana", "slep") == "superuser"


def test_the_apps_not_picked_are_not_granted(ready):
    """The point of the whole feature: admin of two apps and not of a third."""
    c, m = ready
    _grant(c, subject="dana", app=["controller", "slep"])

    assert m.effective_role("dana", "flashback") is None, (
        "a grant leaked into an app that was never ticked")


def test_three_apps_in_one_submit(ready):
    c, m = ready
    _grant(c, subject="dana", app=["controller", "slep", "connect"])
    assert _apps_granted(m) == ["connect", "controller", "slep"]


def test_one_app_still_works(ready):
    """An older client posts a single `app=` value. It arrives as a one-item
    list and must behave exactly as it did before."""
    c, m = ready
    _grant(c, subject="dana", app="controller")

    assert _apps_granted(m) == ["controller"]
    assert m.effective_role("dana", "slep") is None


def test_the_confirmation_names_every_app_it_wrote(ready):
    c, m = ready
    body = _grant(c, subject="dana", app=["controller", "slep", "connect"]).text

    for label in ("Controller", "Engineering Platform", "Connect"):
        assert label in body, f"{label} is missing from the confirmation:\n{body[:400]}"
    assert " and " in body, "the confirmation does not read as a sentence"


# ------------------------------------------------------------- every app wins

def test_every_app_absorbs_the_individual_ticks(ready):
    """One submit carries one role, and '*' already matches every app at that
    role. Writing the individual rows too would only pad the Access table."""
    c, m = ready
    _grant(c, subject="dana", app=["*", "controller", "slep"])

    assert _apps_granted(m) == ["*"], (
        "every-app was ticked and individual rows were written anyway")
    assert m.effective_role("dana", "flashback") == "superuser"


# ------------------------------------------------------------ nothing ticked

def test_an_empty_pick_is_refused_not_read_as_every_app(ready):
    """The dangerous default. A checkbox group posts NOTHING when nothing is
    ticked; the old <select> always posted something. Silently reading that as
    ANY_APP hands the widest grant on the page to somebody who ticked nothing."""
    c, m = ready
    r = _grant(c, subject="dana", app=[])

    assert r.status_code == 400, r.status_code
    assert _apps_granted(m) == [], (
        "an empty submit granted something: %r" % (_apps_granted(m),))


def test_an_empty_pick_says_what_to_do(ready):
    c, m = ready
    body = _grant(c, subject="dana", app=[]).text
    assert "at least one app" in body, body[:400]


# ---------------------------------------------------------------- all or none

def test_a_bad_app_in_the_list_writes_nothing(ready):
    """set_grant opens its own connection per call, so the loop CAN half-write.
    If it does, the error names one app and the administrator has no way to tell
    which of the others landed."""
    c, m = ready
    r = _grant(c, subject="dana", app=["controller", "not-an-app", "slep"])

    assert r.status_code == 400, r.status_code
    assert _apps_granted(m) == [], (
        "a rejected submit left grants behind: %r" % (_apps_granted(m),))


def test_a_bad_subject_with_several_apps_writes_nothing(ready):
    c, m = ready
    r = _grant(c, subject="nobody-here", app=["controller", "slep"])

    assert r.status_code == 400, r.status_code
    assert _apps_granted(m, "nobody-here") == []


# ------------------------------------------------------------------- the form

def test_the_form_offers_a_checkbox_for_every_app(ready):
    c, m = ready
    body = c.get("/admin/access").text

    for a in m.APPS:
        assert f"name=app value='{a}'" in body, (
            f"{a} has no checkbox on the Access page")
    assert f"name=app value='{m.ANY_APP}'" in body, "no 'every app' checkbox"


def test_the_form_no_longer_limits_the_pick_to_one(ready):
    c, m = ready
    body = c.get("/admin/access").text
    assert "<select name=app>" not in body, (
        "the single-pick dropdown is still on the page")


def test_the_checkboxes_cover_exactly_the_grantable_apps(ready):
    """A seventh app added to APPS must appear here without anyone remembering
    to edit the form -- the boxes are built from APPS, and this says so."""
    c, m = ready
    body = c.get("/admin/access").text
    import re
    offered = set(re.findall(r"name=app value='([^']+)'", body))
    assert offered == set(m.APPS) | {m.ANY_APP}, offered
