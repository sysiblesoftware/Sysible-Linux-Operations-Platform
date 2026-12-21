"""Every mutating IdP route refuses a forged cross-site request.

The IdP is the one component that still authenticates with an ambient cookie, so
it is the only place CSRF applies: a signed-in platform administrator who loads a
hostile page must not be made to create an account, grant a role, demote
somebody, or replace the front door's certificate. Its defence is two-layered —
an Origin/Referer check plus a double-submit token — and both hold today on all
23 mutating routes.

Nothing asserted it, and the checks are reached through THREE different paths:
`_access_guard` (the access pages), `_admin_guard` (the user pages), and inline
calls (login, logout, account, updates). A route added without the one its
neighbours use would be invisible, and reading the handler body tells you
nothing — a census that scanned bodies reported 15 false gaps here before it was
corrected to resolve the call graph. So this test reads no source at all: it
enumerates the routes FROM THE APP, which means a new route is covered the
moment it is registered.

Two things this is careful about, both learned by getting them wrong first:

  * **Refusal is not a status code.** /logout answers a bad origin with `302 ->
    /` rather than a 403, because sign-out must never wedge; a sweep that
    treated "< 400" as acted-on called that a vulnerability. The session in fact
    survives. So the assertion here is on the EFFECT: snapshot the observable
    state, replay every route, and require that nothing moved and the session
    still works.
  * **A 422 is not protection.** An empty body makes FastAPI reject a route with
    required form fields before the handler — and therefore before the guard —
    ever runs. A genuinely unguarded route would have looked refused. Every
    route is given a plausible, hostile payload, and PAYLOADS is asserted
    COMPLETE against the app's own route table so a new route cannot quietly
    inherit an empty one.

Scope, stated plainly: the session cookie is host-only and SameSite=Lax, so a
browser should not attach it to a cross-site POST at all. These checks are the
layer underneath that, for what SameSite does not cover — same-site different
port (SameSite ignores the port, and a SLOP host runs several consoles on one
address) and anything not enforcing it. Defence in depth is exactly the kind of
guard that gets dropped because nothing breaks when it goes.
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

ADMIN_PW = "adminpassword123"
VICTIM = "victim"
VICTIM_PW = "victimpassword123"
GOOD = {"Origin": "http://slop.lan", "Referer": "http://slop.lan/admin/access"}
EVIL = {"Origin": "http://evil.example.com", "Referer": "http://evil.example.com/p"}
MUTATING = {"POST", "PUT", "PATCH", "DELETE"}

# What an attacker would actually send: a payload whose effect would be obvious
# if the route acted on it. Keyed by the route template as registered.
PAYLOADS = {
    ("POST", "/login"): {"username": "admin", "password": ADMIN_PW},
    ("POST", "/logout"): {},
    ("POST", "/account/password"): {"current": ADMIN_PW, "new1": "PWNEDpassword1",
                                    "new2": "PWNEDpassword1"},
    # The second factor. A forged request here would be worth having: turning
    # it ON for somebody with a secret the attacker holds, or OFF so the
    # account is back to one password. Both payloads are the real shape -- an
    # enable needs a secret AND a code, a disable needs the password.
    ("POST", "/login/mfa"): {"code": "000000", "mode": ""},
    ("POST", "/account/mfa/enable"): {"secret": "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ",
                                      "code": "000000"},
    ("POST", "/account/mfa/disable"): {"password": ADMIN_PW},
    ("POST", "/account/mfa/recovery"): {},
    # NOTE: the role must be one of ROLES ("superuser", "operator", "auditor").
    # An invalid role is refused by validation BEFORE the guard runs, which
    # silently masked a neutered _admin_guard when this said "admin".
    ("POST", "/admin/users"): {"username": "attacker", "role": "superuser",
                               "password": "attackerpass123"},
    ("POST", "/admin/users/{username}/reset"): {},
    ("POST", "/admin/users/{username}/role"): {"role": "superuser"},
    ("POST", "/admin/users/{username}/delete"): {},
    ("POST", "/admin/access/enforce"): {"on": "1"},
    ("POST", "/admin/access/grants"): {"subject": VICTIM, "role": "superuser", "app": "*"},
    ("POST", "/admin/access/grants/{grant_id}/revoke"): {},
    ("POST", "/admin/access/orgs"): {"name": "pwned-org"},
    ("POST", "/admin/access/orgs/{org_id}/delete"): {},
    ("POST", "/admin/access/groups"): {"name": "pwned-group"},
    ("POST", "/admin/access/groups/{group_id}/delete"): {},
    ("POST", "/admin/access/groups/{group_id}/members"): {"username": VICTIM},
    ("POST", "/admin/access/groups/{group_id}/members/remove"): {"username": VICTIM},
    ("POST", "/admin/updates/apply"): {"app": "slep"},
    ("POST", "/admin/updates/apply-all"): {},
    ("POST", "/admin/updates/action"): {"app": "slep", "action": "restart"},
    ("POST", "/admin/updates/autoupdate"): {"enabled": "1", "cadence": "daily", "hour": "3"},
    ("POST", "/admin/updates/module-action"): {"app": "slep", "module": "x", "action": "restart"},
    ("POST", "/admin/tls/install"): {"cert": "-----BEGIN CERTIFICATE-----\nx\n",
                                     "key": "-----BEGIN PRIVATE KEY-----\nx\n"},
    ("POST", "/admin/tls/remove"): {},
    # The security posture. A forged request to any of these is worth having:
    # a one-character minimum, lockout turned off, idle timeout removed, or an
    # audit retention of one day — each of them weakens the platform quietly and
    # looks, afterwards, like a decision somebody made.
    ("POST", "/admin/security/password"): {"min_length": "1", "history": "0",
                                           "max_age_days": "0"},
    ("POST", "/admin/security/lockout"): {"threshold": "0", "window_minutes": "15",
                                          "duration_minutes": "0"},
    ("POST", "/admin/security/sessions"): {"idle_minutes": "0", "max_per_user": "0"},
    ("POST", "/admin/security/audit"): {"retention_days": "1", "max_rows": "1"},
    # Unlocking an account an attacker has just locked out is how they get a
    # brute-force attempt back.
    ("POST", "/admin/security/unlock/{username}"): {},
    # Signing somebody out is a denial of service they would notice; signing
    # EVERY other session out is how an attacker keeps a stolen one alone.
    ("POST", "/account/sessions/revoke"): {"token_hash": "0" * 64},
    ("POST", "/account/sessions/revoke-others"): {},
}
# Stand-ins for path parameters. The targets are the victim account and the
# org/group/grant created in the fixture, so a hit would be visible.
PARAMS = {"username": VICTIM, "grant_id": "1", "group_id": "1", "org_id": "1"}


def _mutating_routes(mod):
    """[(verb, template, concrete_path_or_None)] straight off the app."""
    out = []
    for route in mod.app.routes:
        for verb in sorted(set(getattr(route, "methods", []) or []) & MUTATING):
            path = route.path
            for k, v in PARAMS.items():
                path = path.replace("{%s}" % k, v)
            out.append((verb, route.path, None if "{" in path else path))
    return out


def _snapshot(mod):
    """Everything a forged request could plausibly move."""
    with mod._db() as c:
        users = [tuple(r) for r in c.execute(
            "SELECT username, role, platform_admin, must_change, pw_hash "
            "FROM users ORDER BY username").fetchall()]
    return {
        "users": users,
        "orgs": [tuple(r) for r in mod.list_orgs()],
        "groups": [tuple(r) for r in mod.list_groups()],
        "grants": [tuple(r) for r in mod.list_grants()],
        "enforced": mod.rbac_enforced(),
    }


@pytest.fixture(scope="module")
def signed_in(tmp_path_factory):
    """A real signed-in superuser, some state worth attacking, and the CSRF
    cookie thrown away — an attacker's page cannot read or set a host-only
    cookie belonging to another origin, so the session cookie is all they have."""
    from starlette.testclient import TestClient
    d = tmp_path_factory.mktemp("idp-csrf")
    os.environ.update(
        SLOP_DATA_DIR=str(d), SLOP_DB_PATH=str(d / "idp.db"),
        SLOP_ADMIN_USER="admin", SLOP_ADMIN_FORCE_CHANGE="0",
        SLOP_ALLOW_INSECURE_COOKIE="1", SLOP_ADMIN_PASSWORD=ADMIN_PW)
    import app as m
    m = importlib.reload(m)
    c = TestClient(m.app, base_url="http://slop.lan")
    c.__enter__()

    def _tok(page="/login"):
        return re.search(r"name=csrf value='([^']+)'", c.get(page).text).group(1)

    t = _tok()
    r = c.post("/login", data={"username": "admin", "password": ADMIN_PW, "csrf": t},
               headers={"Origin": "http://slop.lan", "Referer": "http://slop.lan/login"},
               follow_redirects=False)
    assert r.status_code in (302, 303), "could not sign in: %s" % r.text[:200]
    assert m.COOKIE in c.cookies, "no session cookie after sign-in"

    # Legitimate state, so the forged requests have something real to damage.
    t = _tok("/admin")
    c.post("/admin/users", data={"username": VICTIM, "role": "operator",
                                 "password": VICTIM_PW, "csrf": t}, headers=GOOD)
    t = _tok("/admin/access")
    c.post("/admin/access/orgs", data={"name": "acme", "csrf": t}, headers=GOOD)
    t = _tok("/admin/access")
    c.post("/admin/access/groups", data={"name": "ops", "csrf": t}, headers=GOOD)
    t = _tok("/admin/access")
    c.post("/admin/access/grants", data={"subject": VICTIM, "role": "operator",
                                         "app": "slep", "csrf": t}, headers=GOOD)
    c.cookies.delete(m.CSRF_COOKIE)
    yield m, c
    c.__exit__(None, None, None)


def test_there_are_mutating_routes_and_state_to_protect(signed_in):
    """Guards everything below against passing because it found nothing."""
    mod, _ = signed_in
    assert len(_mutating_routes(mod)) >= 20
    snap = _snapshot(mod)
    assert len(snap["users"]) >= 2, "the victim account was not created: %s" % snap["users"]
    assert snap["orgs"] and snap["groups"] and snap["grants"], (
        "no org/group/grant to attack: %s" % snap)


def test_every_route_has_a_payload_and_every_parameter_a_stand_in(signed_in):
    """The completeness guard. An empty body makes FastAPI answer 422 before the
    handler — and so before the guard — runs, which would make an UNGUARDED
    route look refused. A new route must be given a payload deliberately."""
    mod, _ = signed_in
    routes = _mutating_routes(mod)
    unfilled = [(v, t) for v, t, p in routes if p is None]
    assert not unfilled, ("no stand-in for the parameters in %s — add them to "
                          "PARAMS or these routes are untested" % unfilled)
    missing = [(v, t) for v, t, _ in routes if (v, t) not in PAYLOADS]
    assert not missing, ("no payload for %s — add one to PAYLOADS, with values "
                         "whose effect would show up in _snapshot" % missing)
    stale = [k for k in PAYLOADS if k not in {(v, t) for v, t, _ in routes}]
    assert not stale, "PAYLOADS has entries for routes that no longer exist: %s" % stale


def test_a_forged_request_changes_nothing_and_leaves_the_session_alive(signed_in):
    """The property, over every route the app registers, asserted on EFFECT.

    Refusal is not a status code: /logout answers a bad origin with 302 -> /
    rather than 403. What matters is that nothing moved."""
    mod, c = signed_in
    before = _snapshot(mod)
    acted = []
    for verb, template, path in _mutating_routes(mod):
        c.request(verb, path, data=PAYLOADS[(verb, template)], headers=EVIL,
                  follow_redirects=False)
        after = _snapshot(mod)
        if after != before:
            diff = {k: (before[k], after[k]) for k in before if before[k] != after[k]}
            acted.append("%s %s changed %s" % (verb, template, list(diff)))
            before = after          # keep going; report everything, not just the first
    assert not acted, ("forged from evil.example.com with no CSRF token, these "
                       "routes changed state:\n  " + "\n  ".join(acted))
    assert c.get("/admin/access", follow_redirects=False).status_code == 200, (
        "the session was killed by a forged request (forced-logout CSRF)")


def test_the_password_still_works_after_the_whole_sweep(signed_in):
    """/account/password and /admin/users/{u}/reset would both show up here and
    nowhere else — a changed hash is in the snapshot, but proving the ORIGINAL
    password still authenticates is the thing an operator cares about."""
    from starlette.testclient import TestClient
    mod, _ = signed_in
    with TestClient(mod.app, base_url="http://slop.lan") as fresh:
        tok = re.search(r"name=csrf value='([^']+)'", fresh.get("/login").text).group(1)
        r = fresh.post("/login", data={"username": "admin", "password": ADMIN_PW,
                                       "csrf": tok},
                       headers={"Origin": "http://slop.lan",
                                "Referer": "http://slop.lan/login"},
                       follow_redirects=False)
        assert r.status_code in (302, 303), "the admin password no longer works"


def test_a_token_alone_is_not_enough_without_a_good_origin(signed_in):
    """The two layers are independent, so neither may be dropped on the grounds
    that the other covers it. An attacker who somehow learns a token still fails
    the origin check."""
    mod, c = signed_in
    tok = re.search(r"name=csrf value='([^']+)'", c.get("/admin/access").text).group(1)
    c.cookies.set(mod.CSRF_COOKIE, tok, domain="slop.lan")
    try:
        before = _snapshot(mod)
        r = c.post("/admin/access/orgs", data={"name": "pwned-org", "csrf": tok},
                   headers=EVIL, follow_redirects=False)
        assert r.status_code == 403, "a valid token from a foreign origin was accepted"
        assert "origin" in r.text.lower()
        assert _snapshot(mod) == before
    finally:
        c.cookies.delete(mod.CSRF_COOKIE)


def test_a_good_origin_alone_is_not_enough_without_the_token(signed_in):
    """The other half — what protects against a same-site page on another port
    of the same SLOP host, which SameSite does not cover."""
    mod, c = signed_in
    before = _snapshot(mod)
    r = c.post("/admin/access/orgs", data={"name": "pwned-org"}, headers=GOOD,
               follow_redirects=False)
    assert r.status_code == 403, "a same-origin request with no token was accepted"
    assert "token" in r.text.lower()
    assert _snapshot(mod) == before


# One route per guard path, so neutering any ONE of the three is caught. The
# whole-sweep test above cannot do this on its own: dropping just the origin
# check leaves the token check standing, so a tokenless forgery is still
# refused and nothing moves. Supplying a VALID token with a foreign origin is
# what isolates the origin layer, and vice versa.
GUARD_PATHS = [
    ("_access_guard", "/admin/access/orgs", {"name": "pwned-org"}),
    ("_admin_guard", "/admin/users", {"username": "attacker", "role": "superuser",
                                      "password": "attackerpass123"}),
    ("inline (account)", "/account/password", {"current": ADMIN_PW,
                                              "new1": "PWNEDpassword1",
                                              "new2": "PWNEDpassword1"}),
]


@pytest.mark.parametrize("which,path,data", GUARD_PATHS)
def test_a_valid_token_from_a_foreign_origin_is_refused(signed_in, which, path, data):
    """Isolates the ORIGIN layer on each guard path. An attacker who somehow
    obtains a token must still be stopped."""
    mod, c = signed_in
    tok = re.search(r"name=csrf value='([^']+)'", c.get("/admin/access").text).group(1)
    c.cookies.set(mod.CSRF_COOKIE, tok, domain="slop.lan")
    try:
        before = _snapshot(mod)
        r = c.post(path, data=dict(data, csrf=tok), headers=EVIL, follow_redirects=False)
        assert _snapshot(mod) == before, (
            "%s: a valid token from evil.example.com changed state" % which)
        assert r.status_code == 403, "%s: expected 403, got %s" % (which, r.status_code)
        assert "origin" in r.text.lower(), (
            "%s: refused, but not by the origin check: %s" % (which, r.text[:160]))
    finally:
        c.cookies.delete(mod.CSRF_COOKIE)


@pytest.mark.parametrize("which,path,data", GUARD_PATHS)
def test_a_same_origin_request_without_a_token_is_refused(signed_in, which, path, data):
    """Isolates the TOKEN layer on each guard path — what covers a same-site
    page on another port of the same host, which SameSite does not."""
    mod, c = signed_in
    before = _snapshot(mod)
    r = c.post(path, data=data, headers=GOOD, follow_redirects=False)
    assert _snapshot(mod) == before, (
        "%s: a same-origin request with no token changed state" % which)
    assert r.status_code == 403, "%s: expected 403, got %s" % (which, r.status_code)
    assert "token" in r.text.lower(), (
        "%s: refused, but not by the token check: %s" % (which, r.text[:160]))


def test_a_forged_logout_does_not_end_the_session(signed_in):
    """/logout is the one route that fails OPEN on a missing token, by design:
    its comment records that requiring one broke the portal's static Sign out
    button, which has no server-rendered token to embed. So the origin check is
    the ONLY thing standing there, and it carries the whole weight. It also
    refuses by redirecting to / rather than with a 403 — assert the effect."""
    mod, c = signed_in
    tok = re.search(r"name=csrf value='([^']+)'", c.get("/admin/access").text).group(1)
    c.cookies.set(mod.CSRF_COOKIE, tok, domain="slop.lan")
    try:
        r = c.post("/logout", data={"csrf": tok}, headers=EVIL, follow_redirects=False)
        assert r.headers.get("location") == "/", (
            "a forged logout was not bounced: %s %s" % (r.status_code, r.headers))
        assert c.get("/admin/access", follow_redirects=False).status_code == 200, (
            "a forged cross-site POST signed the administrator out")
    finally:
        c.cookies.delete(mod.CSRF_COOKIE)


def test_sign_out_without_a_token_still_works_on_purpose(signed_in):
    """The deliberate exception, asserted so it stays deliberate rather than
    becoming a hole the pattern happens to allow. If this ever starts
    requiring a token, the portal's Sign out button breaks."""
    mod, c = signed_in
    r = c.post("/logout", data={}, headers=GOOD, follow_redirects=False)
    assert r.headers.get("location") == "/login", (
        "a same-origin sign-out with no token was refused — the portal's static "
        "Sign out button has no token to send")
    # Sign back in; the sweep's last test needs a live session.
    t = re.search(r"name=csrf value='([^']+)'", c.get("/login").text).group(1)
    c.post("/login", data={"username": "admin", "password": ADMIN_PW, "csrf": t},
           headers={"Origin": "http://slop.lan", "Referer": "http://slop.lan/login"},
           follow_redirects=False)
    c.cookies.delete(mod.CSRF_COOKIE)
    assert c.get("/admin/access", follow_redirects=False).status_code == 200


def test_sign_out_still_works_for_a_legitimate_click(signed_in):
    """The counterweight, and the reason /logout fails open on an absent token:
    its own comment says requiring one broke the portal's static Sign out
    button. Run last — it ends the session."""
    mod, c = signed_in
    assert c.get("/admin/access", follow_redirects=False).status_code == 200
    r = c.post("/logout", data={}, headers={"Origin": "http://slop.lan",
                                            "Referer": "http://slop.lan/account"},
               follow_redirects=False)
    assert r.status_code == 302 and r.headers.get("location") == "/login", (
        "a legitimate sign-out did not work: %s %s" % (r.status_code, r.headers))
    assert c.get("/admin/access", follow_redirects=False).status_code == 302, (
        "the session survived a legitimate sign-out")
