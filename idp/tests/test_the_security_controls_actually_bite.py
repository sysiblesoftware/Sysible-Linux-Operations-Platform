"""Password policy, account lockout, session control and audit retention.

Asked for as "Sysible controller enterprise edition had mfa and bunch of other
security controls. Add those to slop", narrowed to these four. The second factor
shipped first and has its own file.

A security setting that is stored and never consulted is worse than no setting:
it is a posture an estate believes it has. So none of these tests look at the
form. They set a policy and then try to do the thing it forbids.

Three rules the tests hold the implementation to, because each one is a way this
kind of feature turns into an outage:

  * Expiry forces a CHANGE, never a refusal. A password policy that locks the
    estate out has locked out the account that would fix it.
  * A session cap drops the OLDEST session, never the newest. Refusing the new
    sign-in locks somebody out of their own account from a new device.
  * A lock always has a way back that does not need the locked-out person.

Run: pytest idp/tests/test_the_security_controls_actually_bite.py
"""
import importlib
import os
import re
import sys
import time
import warnings

import pytest

warnings.filterwarnings("ignore")
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import security  # noqa: E402

PW = "adminpassword123"
VICTIM = "victim"
VICTIM_PW = "victimpassword123"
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


def _csrf(c, page="/account"):
    """The double-submit token. Prefers the hidden field the page renders, and
    falls back to the cookie — a page with nothing to submit (one session, so no
    "sign out everywhere else" button) carries no field, and that is correct."""
    body = c.get(page).text
    found = re.search(r"name=csrf value='([^']+)'", body)
    if found:
        return found.group(1)
    import app as _m
    tok = c.cookies.get(_m.CSRF_COOKIE)
    assert tok, f"{page} rendered no csrf field and set no csrf cookie"
    return tok


def _login(c, user="admin", pw=PW, follow=False):
    tok = _csrf(c, "/login")
    return c.post("/login", data={"username": user, "password": pw, "csrf": tok},
                  headers=GOOD, follow_redirects=follow)


def _signed_in(c, m):
    _login(c)
    return c


def _make_victim(c, m):
    tok = _csrf(c, "/admin")
    r = c.post("/admin/users", data={"username": VICTIM, "role": "operator",
                                     "password": VICTIM_PW, "csrf": tok}, headers=GOOD)
    assert r.status_code == 200, r.text[:400]
    # Created accounts must change at first sign-in; clear it so these tests are
    # about the policy under test and not about that.
    with m._db() as conn:
        conn.execute("UPDATE users SET must_change=0 WHERE username=?", (VICTIM,))


def _policy(c, path, **fields):
    tok = _csrf(c, "/admin/security")
    r = c.post(path, data={**{k: str(v) for k, v in fields.items()}, "csrf": tok},
               headers=GOOD)
    assert r.status_code == 200, r.text[:400]
    return r


# ---------------------------------------------------------------------------
# Password policy
# ---------------------------------------------------------------------------
def test_the_default_policy_is_what_the_idp_already_did(idp):
    """An upgrade must not acquire rules nobody chose."""
    _c, m = idp
    p = m.pw_policy()
    assert p["min_length"] == 10          # SLOP_MIN_PASSWORD_LEN's old default
    assert not p["require_upper"] and not p["require_digit"]
    assert p["history"] == 0 and p["max_age_days"] == 0


def test_a_complexity_rule_is_enforced_on_a_real_change(idp):
    c, m = idp
    _signed_in(c, m)
    _policy(c, "/admin/security/password", min_length=12, require_upper=1,
            require_digit=1, require_symbol=1)
    tok = _csrf(c, "/account")
    r = c.post("/account/password",
               data={"current": PW, "new1": "alllowercase", "new2": "alllowercase",
                     "csrf": tok}, headers=GOOD)
    assert r.status_code == 400
    assert m._verify_password(PW, m._get_user("admin")["pw_hash"]), \
        "the password changed despite the policy"


def test_every_reason_is_given_at_once(idp):
    """Being told "too short", fixing it, and then being told "needs a digit" is
    three round trips for one form."""
    c, m = idp
    _signed_in(c, m)
    _policy(c, "/admin/security/password", min_length=20, require_upper=1,
            require_digit=1, require_symbol=1)
    tok = _csrf(c, "/account")
    r = c.post("/account/password", data={"current": PW, "new1": "short", "new2": "short",
                                          "csrf": tok}, headers=GOOD)
    body = r.text
    assert "at least 20" in body
    assert "upper-case" in body and "digit" in body and "symbol" in body


def test_the_obvious_passwords_are_refused_whatever_the_complexity_rules_say(idp):
    c, m = idp
    _signed_in(c, m)
    _policy(c, "/admin/security/password", min_length=10, require_upper=1,
            require_digit=1, require_symbol=1, reject_common=1)
    tok = _csrf(c, "/account")
    # Passes every complexity rule above, and is the first thing tried.
    r = c.post("/account/password", data={"current": PW, "new1": "Password123!",
                                          "new2": "Password123!", "csrf": tok},
               headers=GOOD)
    assert r.status_code == 400
    assert "attacker tries" in r.text


def test_the_policy_applies_to_an_administrators_temporary_password(idp):
    """It is a working credential for the whole platform until the person changes
    it, and "it is only temporary" is how a weak one ends up in a chat message."""
    c, m = idp
    _signed_in(c, m)
    _policy(c, "/admin/security/password", min_length=16)
    tok = _csrf(c, "/admin")
    r = c.post("/admin/users", data={"username": "newbie", "role": "operator",
                                     "password": "shortpw123", "csrf": tok},
               headers=GOOD)
    assert r.status_code == 400
    assert "at least 16" in r.text
    assert m._get_user("newbie") is None


def test_a_previous_password_is_refused_when_history_is_on(idp):
    c, m = idp
    _signed_in(c, m)
    _policy(c, "/admin/security/password", min_length=10, history=3)
    first, second = "firstpassword1", "secondpassword2"
    for new in (first, second):
        tok = _csrf(c, "/account")
        cur = PW if new == first else first
        r = c.post("/account/password", data={"current": cur, "new1": new, "new2": new,
                                              "csrf": tok}, headers=GOOD,
                   follow_redirects=False)
        # 303 to the portal: the IdP does not serve "/" (Caddy does), so the
        # redirect must not be followed or the test reads Caddy's absence as a
        # failed password change.
        assert r.status_code == 303, r.text[:300]
    # Back to the first: within the remembered depth, so refused.
    tok = _csrf(c, "/account")
    r = c.post("/account/password", data={"current": second, "new1": first,
                                          "new2": first, "csrf": tok}, headers=GOOD)
    assert r.status_code == 400
    assert "last 3 passwords" in r.text


def test_history_is_remembered_even_while_the_policy_keeps_nothing(idp):
    """A policy turned ON tomorrow with an empty history would accept the very
    password it was turned on to forbid, and nobody would know why."""
    c, m = idp
    _signed_in(c, m)
    tok = _csrf(c, "/account")
    c.post("/account/password", data={"current": PW, "new1": "brandnewpassword1",
                                      "new2": "brandnewpassword1", "csrf": tok},
           headers=GOOD, follow_redirects=False)
    with m._db() as conn:
        n = conn.execute("SELECT COUNT(*) n FROM password_history WHERE username='admin'"
                         ).fetchone()["n"]
    assert n >= 1, "nothing was remembered while history was 0"


def test_an_expired_password_forces_a_change_and_does_not_refuse_the_sign_in(idp):
    """The rule that keeps this a security control instead of an outage."""
    c, m = idp
    _signed_in(c, m)
    _make_victim(c, m)
    _policy(c, "/admin/security/password", min_length=10, max_age_days=30)
    with m._db() as conn:
        conn.execute("UPDATE users SET pw_changed_at=? WHERE username=?",
                     (int(time.time()) - 60 * 86400, VICTIM))

    v = TestClientFor(m)
    r = _login(v, VICTIM, VICTIM_PW)
    assert r.status_code == 302, r.text[:300]
    assert r.headers["location"].startswith("/account"), r.headers["location"]
    assert m._get_user(VICTIM)["must_change"] == 1
    # ...and they were not refused at the door: a session exists and the change
    # form is reachable. /auth/verify deliberately 401s while must_change is set,
    # which is what holds them at the form instead of letting them into the apps.
    assert v.cookies.get(m.COOKIE), "no session was issued"
    assert v.get("/account").status_code == 200
    assert m.sessions_for(VICTIM), "the sign-in was refused outright"
    v.__exit__(None, None, None)


def test_a_password_inside_its_age_is_not_disturbed(idp):
    c, m = idp
    _signed_in(c, m)
    _make_victim(c, m)
    _policy(c, "/admin/security/password", min_length=10, max_age_days=30)
    v = TestClientFor(m)
    r = _login(v, VICTIM, VICTIM_PW)
    assert r.headers["location"] == "/"
    assert m._get_user(VICTIM)["must_change"] == 0
    v.__exit__(None, None, None)


def TestClientFor(m):
    from starlette.testclient import TestClient
    c = TestClient(m.app, base_url="http://slop.lan")
    c.__enter__()
    return c


# ---------------------------------------------------------------------------
# Account lockout
# ---------------------------------------------------------------------------
def test_lockout_is_off_until_somebody_turns_it_on(idp):
    c, m = idp
    _signed_in(c, m)
    _make_victim(c, m)
    v = TestClientFor(m)
    for _ in range(6):
        assert _login(v, VICTIM, "wrong").status_code == 401
    # Still the right password works: no threshold, no lock.
    assert _login(v, VICTIM, VICTIM_PW).status_code == 302
    v.__exit__(None, None, None)


def test_crossing_the_threshold_locks_the_account(idp):
    c, m = idp
    _signed_in(c, m)
    _make_victim(c, m)
    _policy(c, "/admin/security/lockout", threshold=3, window_minutes=15,
            duration_minutes=15)
    v = TestClientFor(m)
    assert _login(v, VICTIM, "wrong").status_code == 401
    assert _login(v, VICTIM, "wrong").status_code == 401
    r = _login(v, VICTIM, "wrong")
    assert r.status_code == 423, r.status_code
    assert "locked" in r.text
    # THE RIGHT PASSWORD NO LONGER WORKS. That is the whole control.
    r = _login(v, VICTIM, VICTIM_PW)
    assert r.status_code == 423
    assert "locked" in r.text
    v.__exit__(None, None, None)


def test_a_locked_account_is_told_it_is_locked(idp):
    """"Invalid username or password" to the right password sends somebody to
    reset a password that is not the problem."""
    c, m = idp
    _signed_in(c, m)
    _make_victim(c, m)
    _policy(c, "/admin/security/lockout", threshold=1, duration_minutes=15)
    v = TestClientFor(m)
    _login(v, VICTIM, "wrong")
    r = _login(v, VICTIM, VICTIM_PW)
    assert "This account is locked" in r.text
    assert "minute" in r.text
    v.__exit__(None, None, None)


def test_a_lock_lifts_itself_when_its_time_is_up(idp):
    c, m = idp
    _signed_in(c, m)
    _make_victim(c, m)
    _policy(c, "/admin/security/lockout", threshold=1, duration_minutes=15)
    v = TestClientFor(m)
    _login(v, VICTIM, "wrong")
    assert _login(v, VICTIM, VICTIM_PW).status_code == 423
    with m._db() as conn:        # wind the lock into the past
        conn.execute("UPDATE users SET locked_until=? WHERE username=?",
                     (int(time.time()) - 1, VICTIM))
    assert _login(v, VICTIM, VICTIM_PW).status_code == 302
    v.__exit__(None, None, None)


def test_an_indefinite_lock_says_an_administrator_has_to_lift_it(idp):
    c, m = idp
    _signed_in(c, m)
    _make_victim(c, m)
    _policy(c, "/admin/security/lockout", threshold=1, duration_minutes=0)
    v = TestClientFor(m)
    _login(v, VICTIM, "wrong")
    r = _login(v, VICTIM, VICTIM_PW)
    assert r.status_code == 423
    assert "administrator" in r.text
    v.__exit__(None, None, None)


def test_an_administrator_can_see_and_lift_a_lock(idp):
    c, m = idp
    _signed_in(c, m)
    _make_victim(c, m)
    _policy(c, "/admin/security/lockout", threshold=1, duration_minutes=0)
    v = TestClientFor(m)
    _login(v, VICTIM, "wrong")
    page = c.get("/admin/security").text
    assert VICTIM in page and "Unlock" in page
    tok = _csrf(c, "/admin/security")
    r = c.post(f"/admin/security/unlock/{VICTIM}", data={"csrf": tok}, headers=GOOD)
    assert r.status_code == 200
    assert _login(v, VICTIM, VICTIM_PW).status_code == 302
    v.__exit__(None, None, None)


def test_resetting_a_password_also_lifts_the_lock(idp):
    """Otherwise an administrator hands somebody a working password the account
    still refuses, and neither of them can tell why."""
    c, m = idp
    _signed_in(c, m)
    _make_victim(c, m)
    _policy(c, "/admin/security/lockout", threshold=1, duration_minutes=0)
    v = TestClientFor(m)
    _login(v, VICTIM, "wrong")
    tok = _csrf(c, "/admin")
    r = c.post(f"/admin/users/{VICTIM}/reset", data={"csrf": tok}, headers=GOOD)
    temp = re.search(r"Temporary password for &#x27;victim&#x27;: (\S+)", r.text)
    assert temp, r.text[:600]
    assert m._get_user(VICTIM)["locked_until"] == 0
    assert _login(v, VICTIM, temp.group(1)).status_code == 302
    v.__exit__(None, None, None)


def test_the_count_survives_a_restart(idp, tmp_path):
    """The in-memory throttle forgets everything on restart, which hands an
    attacker a fresh allowance every time the service bounces."""
    c, m = idp
    _signed_in(c, m)
    _make_victim(c, m)
    _policy(c, "/admin/security/lockout", threshold=3, duration_minutes=15)
    v = TestClientFor(m)
    _login(v, VICTIM, "wrong")
    _login(v, VICTIM, "wrong")
    v.__exit__(None, None, None)

    import app as m2
    m2 = importlib.reload(m2)              # a restart, same database
    v2 = TestClientFor(m2)
    r = _login(v2, VICTIM, "wrong")        # the third, counted across the restart
    assert r.status_code == 423, r.status_code
    v2.__exit__(None, None, None)


def test_a_wrong_second_factor_counts_towards_the_lock(idp):
    """The password is already known to whoever is at the code form. If only the
    first factor were counted, a stolen password would buy unlimited guesses."""
    import totp
    c, m = idp
    _signed_in(c, m)
    secret = totp.new_secret()
    m._set_totp("admin", secret)
    _policy(c, "/admin/security/lockout", threshold=2, duration_minutes=15)
    v = TestClientFor(m)
    r = _login(v, "admin", PW)
    assert r.headers["location"] == "/login/mfa"
    tok = _csrf(v, "/login/mfa")
    assert v.post("/login/mfa", data={"code": "000000", "csrf": tok},
                  headers=GOOD).status_code == 401
    tok = _csrf(v, "/login/mfa")
    r = v.post("/login/mfa", data={"code": "000000", "csrf": tok}, headers=GOOD)
    assert r.status_code == 423, r.status_code
    v.__exit__(None, None, None)


def test_failures_are_not_counted_against_a_name_that_does_not_exist(idp):
    """There is nothing to lock, and counting them would let anyone fill the
    table by spraying names."""
    c, m = idp
    _signed_in(c, m)
    _policy(c, "/admin/security/lockout", threshold=1, duration_minutes=0)
    v = TestClientFor(m)
    for n in range(5):
        assert _login(v, f"nobody{n}", "wrong").status_code == 401
    with m._db() as conn:
        assert conn.execute("SELECT COUNT(*) n FROM login_failures").fetchone()["n"] == 0
    v.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# Sessions and devices
# ---------------------------------------------------------------------------
def test_a_person_can_see_their_own_sessions(idp):
    c, m = idp
    _signed_in(c, m)
    page = c.get("/account/sessions").text
    assert "Your sessions" in page
    assert "this browser" in page


def test_the_account_page_links_to_both_controls(idp):
    """/account/mfa shipped with no link from anywhere, so the second factor was
    reachable only by typing the URL — which is the same as not existing."""
    c, m = idp
    _signed_in(c, m)
    page = c.get("/account").text
    assert "/account/mfa" in page
    assert "/account/sessions" in page


def test_signing_out_everywhere_else_keeps_this_browser(idp):
    """The control that matters when somebody thinks their password has been
    seen: it must not sign out the browser being used to do it."""
    c, m = idp
    _signed_in(c, m)
    other = TestClientFor(m)
    _login(other, "admin", PW)
    assert other.get("/auth/verify").status_code == 204
    tok = _csrf(c, "/account/sessions")
    r = c.post("/account/sessions/revoke-others", data={"csrf": tok}, headers=GOOD)
    assert r.status_code == 200
    assert c.get("/auth/verify").status_code == 204, "it signed out the wrong browser"
    assert other.get("/auth/verify").status_code == 401
    other.__exit__(None, None, None)


def test_one_session_can_be_ended_by_itself(idp):
    c, m = idp
    _signed_in(c, m)
    other = TestClientFor(m)
    _login(other, "admin", PW)
    rows = m.sessions_for("admin", c.cookies.get(m.COOKIE))
    target = next(r for r in rows if not r["current"])
    tok = _csrf(c, "/account/sessions")
    r = c.post("/account/sessions/revoke",
               data={"token_hash": target["token_hash"], "csrf": tok}, headers=GOOD)
    assert r.status_code == 200
    assert other.get("/auth/verify").status_code == 401
    assert c.get("/auth/verify").status_code == 204
    other.__exit__(None, None, None)


def test_a_session_hash_from_another_account_cannot_be_used(idp):
    c, m = idp
    _signed_in(c, m)
    _make_victim(c, m)
    v = TestClientFor(m)
    _login(v, VICTIM, VICTIM_PW)
    victim_hash = m.sessions_for(VICTIM)[0]["token_hash"]
    tok = _csrf(c, "/account/sessions")
    r = c.post("/account/sessions/revoke", data={"token_hash": victim_hash, "csrf": tok},
               headers=GOOD)
    assert r.status_code == 404
    assert v.get("/auth/verify").status_code == 204, "another account was signed out"
    v.__exit__(None, None, None)


def test_an_idle_session_stops_being_accepted(idp):
    c, m = idp
    _signed_in(c, m)
    _policy(c, "/admin/security/sessions", idle_minutes=30, max_per_user=0)
    assert c.get("/auth/verify").status_code == 204
    with m._db() as conn:
        conn.execute("UPDATE sessions SET last_seen=? WHERE username='admin'",
                     (int(time.time()) - 60 * 60,))
    assert c.get("/auth/verify").status_code == 401
    # ...and the row is gone, not merely refused.
    assert m.sessions_for("admin") == []


def test_an_active_session_is_not_caught_by_the_idle_timeout(idp):
    c, m = idp
    _signed_in(c, m)
    _policy(c, "/admin/security/sessions", idle_minutes=1, max_per_user=0)
    for _ in range(3):
        assert c.get("/auth/verify").status_code == 204


def test_the_cap_drops_the_oldest_session_not_the_newest(idp):
    """Refusing the new sign-in locks somebody out of their own account from a
    new device — and the device they would need to fix it is the one they no
    longer have."""
    c, m = idp
    _signed_in(c, m)
    _policy(c, "/admin/security/sessions", idle_minutes=0, max_per_user=2)
    first = TestClientFor(m)
    _login(first, "admin", PW)
    time.sleep(1.1)                 # created_at has one-second resolution
    second = TestClientFor(m)
    _login(second, "admin", PW)
    # The newest two survive; the admin console's own session was the oldest.
    assert second.get("/auth/verify").status_code == 204, "the NEW sign-in was refused"
    assert first.get("/auth/verify").status_code == 204
    assert c.get("/auth/verify").status_code == 401
    first.__exit__(None, None, None)
    second.__exit__(None, None, None)


def test_a_session_records_where_it_came_from(idp):
    c, m = idp
    tok = _csrf(c, "/login")
    c.post("/login", data={"username": "admin", "password": PW, "csrf": tok},
           headers={**GOOD, "User-Agent": "Mozilla/5.0 (Windows NT 10.0) Chrome/120"})
    row = m.sessions_for("admin")[0]
    assert row["device"] == "Chrome on Windows"
    assert row["ip"]


def test_the_device_is_presented_as_a_claim_not_a_fact(idp):
    """A list that looks authoritative about hardware invites the wrong
    conclusion from an unfamiliar row."""
    c, m = idp
    _signed_in(c, m)
    page = c.get("/account/sessions").text
    assert "what the browser says it is" in page


# ---------------------------------------------------------------------------
# Audit & retention
# ---------------------------------------------------------------------------
def test_a_sign_in_is_recorded(idp):
    c, m = idp
    _signed_in(c, m)
    rows = m.audit_rows(limit=10, event="signin.ok")
    assert rows and rows[0]["actor"] == "admin"
    assert rows[0]["ip"]


def test_a_failed_sign_in_is_recorded_with_why(idp):
    c, m = idp
    _signed_in(c, m)
    _make_victim(c, m)
    v = TestClientFor(m)
    _login(v, VICTIM, "wrong")
    _login(v, "ghost", "wrong")
    rows = m.audit_rows(limit=10, event="signin.failed")
    details = {r["subject"]: r["detail"] for r in rows}
    assert details[VICTIM] == "wrong password"
    assert details["ghost"] == "no such account"
    v.__exit__(None, None, None)


@pytest.mark.parametrize("event", [
    "account.locked", "account.unlocked", "password.changed", "password.reset",
    "user.created", "user.role_changed", "user.deleted",
    "mfa.enabled", "mfa.disabled", "policy.changed",
    "session.revoked_all", "grant.set", "grant.revoked",
])
def test_every_event_this_idp_claims_to_record_is_emitted_somewhere(event):
    """The vocabulary is pinned so a console can offer it as a filter. An event
    name nothing emits is the most convincing kind of empty log."""
    src = open(os.path.join(HERE, "app.py"), encoding="utf-8").read()
    assert f'audit("{event}"' in src, f"nothing ever writes {event}"


def test_the_audit_vocabulary_has_no_names_nothing_writes():
    src = open(os.path.join(HERE, "app.py"), encoding="utf-8").read()
    missing = [e for e in security.AUDIT_EVENTS if f'audit("{e}"' not in src]
    assert missing == [], f"declared but never written: {missing}"


def test_a_policy_change_records_what_changed(idp):
    """"policy.changed" with no values is a note that something happened."""
    c, m = idp
    _signed_in(c, m)
    _policy(c, "/admin/security/password", min_length=14)
    row = m.audit_rows(limit=5, event="policy.changed")[0]
    assert "min_length" in row["detail"] and "14" in row["detail"]
    assert row["actor"] == "admin"


def test_an_unchanged_save_records_nothing(idp):
    c, m = idp
    _signed_in(c, m)
    _policy(c, "/admin/security/password", min_length=14)
    before = len(m.audit_rows(limit=100, event="policy.changed"))
    _policy(c, "/admin/security/password", min_length=14)
    assert len(m.audit_rows(limit=100, event="policy.changed")) == before


def test_the_trail_can_be_filtered_by_a_whole_family_of_events(idp):
    c, m = idp
    _signed_in(c, m)
    _make_victim(c, m)
    v = TestClientFor(m)
    _login(v, VICTIM, "wrong")
    rows = m.audit_rows(limit=50, event="signin.")
    assert rows and all(r["event"].startswith("signin.") for r in rows)
    assert {r["event"] for r in rows} >= {"signin.ok", "signin.failed"}
    v.__exit__(None, None, None)


def test_the_trail_can_be_filtered_by_account(idp):
    c, m = idp
    _signed_in(c, m)
    _make_victim(c, m)
    rows = m.audit_rows(limit=50, subject=VICTIM)
    assert rows and all(VICTIM in (r["subject"], r["actor"]) for r in rows)


def test_retention_removes_what_is_past_it(idp):
    c, m = idp
    _signed_in(c, m)
    with m._db() as conn:
        conn.execute("INSERT INTO security_audit(at, event, actor) VALUES(?,?,?)",
                     (int(time.time()) - 400 * 86400, "signin.ok", "ancient"))
    assert any(r["actor"] == "ancient" for r in m.audit_rows(limit=500))
    _policy(c, "/admin/security/audit", retention_days=30, max_rows=200000)
    assert not any(r["actor"] == "ancient" for r in m.audit_rows(limit=500))


def test_the_default_retention_deletes_nothing(idp):
    """An upgrade must never start deleting an audit trail on its own."""
    c, m = idp
    _signed_in(c, m)
    with m._db() as conn:
        conn.execute("INSERT INTO security_audit(at, event, actor) VALUES(?,?,?)",
                     (int(time.time()) - 4000 * 86400, "signin.ok", "ancient"))
    m._prune_audit(force=True)
    assert any(r["actor"] == "ancient" for r in m.audit_rows(limit=500))


def test_the_ceiling_trims_the_oldest(idp):
    c, m = idp
    _signed_in(c, m)
    with m._db() as conn:
        for i in range(40):
            conn.execute("INSERT INTO security_audit(at, event, actor) VALUES(?,?,?)",
                         (int(time.time()) - (100 - i), "signin.ok", f"u{i}"))
    _policy(c, "/admin/security/audit", retention_days=0, max_rows=10)
    rows = m.audit_rows(limit=500)
    assert len(rows) <= 11, len(rows)
    assert not any(r["actor"] == "u0" for r in rows), "the oldest survived the trim"


def test_an_audit_write_never_breaks_the_thing_it_records(idp, monkeypatch):
    """A trail that can fail the action it records would be the most dangerous
    component in the IdP."""
    c, m = idp

    def boom(*a, **k):
        raise RuntimeError("the audit table is gone")

    monkeypatch.setattr(m, "_db", boom)
    m.audit("signin.ok", actor="admin")        # must not raise


def test_the_trail_downloads_as_a_file(idp):
    c, m = idp
    _signed_in(c, m)
    r = c.get("/admin/security/audit.csv")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers.get("content-disposition", "")
    assert "signin.ok" in r.text and "admin" in r.text


def test_the_security_page_is_superuser_only(idp):
    c, m = idp
    _signed_in(c, m)
    _make_victim(c, m)
    v = TestClientFor(m)
    _login(v, VICTIM, VICTIM_PW)
    assert v.get("/admin/security").status_code == 403
    assert v.get("/admin/security/audit.csv").status_code == 403
    v.__exit__(None, None, None)
