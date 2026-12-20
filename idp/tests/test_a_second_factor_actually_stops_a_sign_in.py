"""A password alone must stop working once a second factor is on.

The point of MFA is not that a code is asked for. It is that the PASSWORD STOPS
BEING ENOUGH -- and the way that fails in practice is subtle: the code form
appears, and a session cookie has already been set behind it, so anyone who
closes the tab and navigates straight to an app is in. So these tests do not
check that a form was rendered. They check what the password alone can reach.

Driven through the real app with a real client: enrol, sign out, sign in again,
and look at what each step actually grants.

Run: pytest idp/tests/test_a_second_factor_actually_stops_a_sign_in.py
"""
import importlib
import os
import re
import sys
import warnings

import pytest

warnings.filterwarnings("ignore")
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import totp  # noqa: E402

PW = "adminpassword123"
GOOD = {"Origin": "http://slop.lan", "Referer": "http://slop.lan/"}


@pytest.fixture()
def idp(tmp_path):
    from starlette.testclient import TestClient
    os.environ.update(
        SLOP_DATA_DIR=str(tmp_path), SLOP_DB_PATH=str(tmp_path / "idp.db"),
        SLOP_ADMIN_USER="admin", SLOP_ADMIN_FORCE_CHANGE="0",
        SLOP_ALLOW_INSECURE_COOKIE="1", SLOP_ADMIN_PASSWORD=PW)
    import app as m
    m = importlib.reload(m)
    c = TestClient(m.app, base_url="http://slop.lan")
    c.__enter__()
    yield c, m
    c.__exit__(None, None, None)


def _csrf(c, page):
    return re.search(r"name=csrf value='([^']+)'", c.get(page).text).group(1)


def _password_login(c, user="admin", pw=PW):
    t = _csrf(c, "/login")
    return c.post("/login", data={"username": user, "password": pw, "csrf": t},
                  headers=GOOD, follow_redirects=False)


def _enrol(c, m):
    """Through the pages an operator uses, not by writing to the database."""
    page = c.get("/account/mfa").text
    secret = re.search(r"name=secret value='([^']+)'", page).group(1)
    t = re.search(r"name=csrf value='([^']+)'", page).group(1)
    r = c.post("/account/mfa/enable",
               data={"secret": secret, "code": totp.totp(secret), "csrf": t},
               headers=GOOD, follow_redirects=False)
    assert r.status_code == 200, f"enrolment was refused: {r.text[:300]}"
    codes = re.findall(r"<code>([a-z0-9]{5}-[a-z0-9]{5})</code>", r.text)
    assert len(codes) == m.RECOVERY_CODES, f"expected recovery codes, got {codes}"
    return secret, codes


# ---- the thing it exists to do ---------------------------------------------

def test_the_password_alone_no_longer_signs_you_in(idp):
    """THE WHOLE POINT. Not "a form appeared" -- the password must not have
    produced a session, because a session is what reaches every app behind the
    gateway."""
    c, m = idp
    _password_login(c)
    _enrol(c, m)
    c.cookies.clear()

    r = _password_login(c)
    assert r.status_code in (302, 303)
    assert r.headers["location"].endswith("/login/mfa"), \
        f"the password went straight through to {r.headers['location']}"
    assert m.COOKIE not in c.cookies, \
        "a session cookie was set by the password alone — the code form is decoration"
    # And the ticket it did get cannot be used as one.
    assert m.MFA_COOKIE in c.cookies, "no pending ticket at all"
    assert m.app and c.get("/auth/verify").status_code != 200, \
        "the half-finished sign-in satisfies /auth/verify"


def test_the_right_code_finishes_the_sign_in(idp):
    c, m = idp
    _password_login(c)
    secret, _ = _enrol(c, m)
    c.cookies.clear()
    _password_login(c)

    t = _csrf(c, "/login/mfa")
    r = c.post("/login/mfa", data={"code": totp.totp(secret), "csrf": t},
               headers=GOOD, follow_redirects=False)
    assert r.status_code in (302, 303), f"the right code was refused: {r.text[:300]}"
    assert m.COOKIE in c.cookies, "no session after a correct code"
    assert m.MFA_COOKIE not in c.cookies or not c.cookies.get(m.MFA_COOKIE), \
        "the pending ticket outlived the sign-in"


def test_a_wrong_code_gets_nothing(idp):
    c, m = idp
    _password_login(c)
    secret, _ = _enrol(c, m)
    c.cookies.clear()
    _password_login(c)

    t = _csrf(c, "/login/mfa")
    wrong = "000000" if totp.totp(secret) != "000000" else "111111"
    r = c.post("/login/mfa", data={"code": wrong, "csrf": t}, headers=GOOD,
               follow_redirects=False)
    assert r.status_code == 401, f"a wrong code was not refused: {r.status_code}"
    assert m.COOKIE not in c.cookies, "a wrong code produced a session"


def test_the_ticket_is_spent_and_cannot_be_replayed(idp):
    """One sign-in, not five minutes of them. Without this a ticket captured
    from a shared machine stays good until it expires."""
    c, m = idp
    _password_login(c)
    secret, _ = _enrol(c, m)
    c.cookies.clear()
    _password_login(c)
    ticket = c.cookies.get(m.MFA_COOKIE)

    t = _csrf(c, "/login/mfa")
    c.post("/login/mfa", data={"code": totp.totp(secret), "csrf": t}, headers=GOOD,
           follow_redirects=False)
    # Same ticket, second time.
    c.cookies.clear()
    c.cookies.set(m.MFA_COOKIE, ticket)
    assert m._resolve_pending_mfa(ticket) is None, \
        "the ticket is still live after it was used"


# ---- recovery ---------------------------------------------------------------

def test_a_recovery_code_works_once_and_then_never_again(idp):
    c, m = idp
    _password_login(c)
    _, codes = _enrol(c, m)
    c.cookies.clear()
    _password_login(c)

    t = _csrf(c, "/login/mfa")
    r = c.post("/login/mfa", data={"code": codes[0], "mode": "recovery", "csrf": t},
               headers=GOOD, follow_redirects=False)
    assert r.status_code in (302, 303), f"a recovery code was refused: {r.text[:300]}"
    assert m.COOKIE in c.cookies, "no session after a valid recovery code"

    # The same code again, on a fresh sign-in.
    c.cookies.clear()
    _password_login(c)
    t = _csrf(c, "/login/mfa")
    r = c.post("/login/mfa", data={"code": codes[0], "mode": "recovery", "csrf": t},
               headers=GOOD, follow_redirects=False)
    assert r.status_code == 401, "a spent recovery code was accepted a second time"


def test_recovery_codes_are_not_readable_back_from_the_console(idp):
    """Stored hashed. A list an administrator can read is a second password,
    not a recovery path."""
    c, m = idp
    _password_login(c)
    _, codes = _enrol(c, m)
    with m._db() as db:
        rows = [r["code_hash"] for r in db.execute("SELECT code_hash FROM recovery_codes")]
    assert rows, "no codes were stored at all"
    for raw in codes:
        assert raw not in rows, "a recovery code is stored in the clear"
        assert m._norm_recovery(raw) not in rows


def test_new_codes_replace_the_old_ones(idp):
    c, m = idp
    _password_login(c)
    _, first = _enrol(c, m)
    t = _csrf(c, "/account/mfa")
    r = c.post("/account/mfa/recovery", data={"csrf": t}, headers=GOOD)
    second = re.findall(r"<code>([a-z0-9]{5}-[a-z0-9]{5})</code>", r.text)
    assert len(second) == m.RECOVERY_CODES and set(second) != set(first)
    assert not m._use_recovery_code("admin", first[0]), \
        "a code from the replaced list still works"


# ---- enrolment and turning it off ------------------------------------------

def test_nothing_is_armed_until_a_code_proves_the_app_has_the_secret(idp):
    """A half-finished enrolment must not leave the account behind a secret
    nobody holds. The candidate is only a form field until it is confirmed."""
    c, m = idp
    _password_login(c)
    page = c.get("/account/mfa").text
    secret = re.search(r"name=secret value='([^']+)'", page).group(1)
    t = re.search(r"name=csrf value='([^']+)'", page).group(1)
    r = c.post("/account/mfa/enable", data={"secret": secret, "code": "000000",
                                            "csrf": t}, headers=GOOD)
    assert r.status_code == 400
    assert not m._mfa_enrolled(m._get_user("admin")), \
        "a wrong code still turned the second factor on"
    c.cookies.clear()
    assert _password_login(c).headers["location"] != "/login/mfa", \
        "the account is now asking for a code nobody can produce"


def test_turning_it_off_needs_the_password(idp):
    """Otherwise a borrowed open session takes the second factor off and the
    account is back to one secret."""
    c, m = idp
    _password_login(c)
    _enrol(c, m)
    t = _csrf(c, "/account/mfa")
    r = c.post("/account/mfa/disable", data={"password": "not-the-password",
                                             "csrf": t}, headers=GOOD)
    assert r.status_code == 401
    assert m._mfa_enrolled(m._get_user("admin")), "it came off without the password"

    t = _csrf(c, "/account/mfa")
    c.post("/account/mfa/disable", data={"password": PW, "csrf": t}, headers=GOOD,
           follow_redirects=False)
    assert not m._mfa_enrolled(m._get_user("admin"))
    assert m.recovery_codes_left("admin") == 0, \
        "the recovery codes outlived the factor they recover"


def test_the_qr_is_in_the_page_and_not_a_url(idp):
    """A QR served from its own URL is a secret with a URL, cacheable by
    anything in between."""
    c, _ = idp
    _password_login(c)
    page = c.get("/account/mfa").text
    assert "<svg" in page, "no QR was rendered at all"
    assert "otpauth://totp/" in page, "no tappable enrolment link for a phone"


def test_enforcement_sends_you_to_enrol_rather_than_locking_you_out(idp):
    """Turning the policy on for people who have not enrolled must not refuse
    the sign-in and leave an estate nobody can reach."""
    c, m = idp
    _password_login(c)
    m._set_setting("mfa_required", "all")
    c.cookies.clear()
    r = _password_login(c)
    assert r.status_code in (302, 303)
    assert "/account/mfa" in r.headers["location"], \
        f"an unenrolled account was sent to {r.headers['location']}"
    assert m.COOKIE in c.cookies, "it refused the sign-in instead of asking to enrol"
