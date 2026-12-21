"""A password route reachable without a session must have an undodgeable limit.

SLOP has five password logins across four components, plus two first-run setup
routes. Each was written independently, and four of them separately arrived at
the same insight and wrote it down:

  idp/app.py              "Throttles on the trusted proxy peer AND the target
                          username, so a spray that rotates the source address
                          still can't exceed the per-account limit."
  slep/backend/app.py     a username key in the DB, "so a restart can't clear a
                          lockout", plus an IP key at 5x
  controller/webgui       "Global backstop ... Keys the decision on nothing the
                          client controls, so XFF spoofing / a spread-out botnet
                          can't sidestep it the way it sidesteps the per-IP
                          bucket."
  controller/backend      "Throttle per USERNAME, not per client IP. Every
                          console login reaches the controller from the single
                          BFF process, so an IP key lumped all admins into one
                          bucket."

Connect had neither half. It keyed on a single composite "<ip>:<user>" and took
the ip from an unconditional read of X-Forwarded-For, so rotating one header
rotated the whole key: 40 wrong passwords gave 40 attempts and 0 lockouts, and
the correct password then worked. See
apps/connect/tests/test_a_login_cannot_be_sprayed_through_a_header.py.

Four components knowing a thing and the fifth not knowing it is not something a
per-component suite can see — each was internally consistent. So this test is
deliberately a CROSS-component one, and it is an inventory rather than a
behaviour check: it finds every password route reachable without a session and
requires each to be listed below with the specific defence it relies on. A new
login endpoint fails this test until somebody writes down which key an attacker
cannot route around.

That is the property worth guarding. "It has a throttle" is not: Connect had
one.
"""
import ast
import pathlib
import re

REPO = pathlib.Path(__file__).resolve().parents[1]
SKIP = {"node_modules", "__pycache__", "tests", ".git", "dist", "venv", ".venv",
        "build", "site-packages"}
VERBS = {"post", "put", "patch"}

# Anything here in the signature or body means the caller already proved who they
# are, so the route is not part of the unauthenticated brute-force surface.
_GUARDED = re.compile(
    r"Depends\(|require_\w+|_require_\w+|current_user|_current\(|session_user|"
    r"_admin_guard|_access_guard|gateway_identity|_authed|require_session|"
    # The IdP's own session-cookie resolver. /account/mfa/disable asks for the
    # password AGAIN on top of a live session -- so that a borrowed open browser
    # cannot take the second factor off -- which made it look to this detector
    # like an unauthenticated password route. It redirects to /login without a
    # session; the brute-force question does not apply to it.
    r"_resolve_session|"
    r"_session_user|verify_token|_need_auth")

# The inventory. Key: (file, route). Value: the defence an attacker cannot route
# around. Adding a row here is a claim that wants a test in that component's own
# suite — the string is the reasoning, not the proof.
DEFENCES = {
    ("idp/app.py", "/login"):
        "a user: bucket beside the ip: one; _throttled() takes the max of both",
    ("apps/slep/backend/app.py", "/login"):
        "a per-username key in the DB (durable across a restart), IP key at 5x",
    ("apps/slep/backend/app.py", "/setup"):
        "not a guessing target: creates the first admin, 409 once one exists, "
        "and refused outright under SSO (where count_admins() never armed it)",
    ("apps/connect/backend/app.py", "/api/login"):
        "a per-username counter; the header is only read when a trusted proxy "
        "is actually in front",
    ("apps/controller/backend/portal_app.py", "/login"):
        "keys on the socket peer only — it never reads X-Forwarded-For",
    ("apps/controller/webgui/server.py", "/api/login"):
        "a global backstop beside the per-IP bucket, plus a configured "
        "trusted-hop count rather than an unconditional rightmost read",
    ("apps/controller/webgui/server.py", "/api/admin/setup"):
        "not a guessing target: creates the first administrator, the controller "
        "returns 409 once any admin exists, and refused outright under SSO",
}


def _password_routes():
    """[(file, route, handler, needs_a_session)] for every password route."""
    out = []
    for py in sorted(REPO.rglob("*.py")):
        if any(p in SKIP for p in py.parts):
            continue
        try:
            tree = ast.parse(py.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            decs = [d.func if isinstance(d, ast.Call) else d for d in node.decorator_list]
            if not any(isinstance(d, ast.Attribute) and d.attr in VERBS for d in decs):
                continue
            body = ast.unparse(node)
            # A password arrives as a declared parameter, out of a body dict, or
            # as an attribute of a Pydantic model (which the first version of
            # this detector missed, hiding the Controller's console login).
            if not (any(a.arg == "password" for a in node.args.args)
                    or re.search(r"get\(['\"]password['\"]\)", body)
                    or re.search(r"\b\w+\.password\b", body)):
                continue
            route = ""
            for d in node.decorator_list:
                if isinstance(d, ast.Call) and d.args:
                    try:
                        route = ast.literal_eval(d.args[0])
                    except Exception:
                        pass
            out.append((str(py.relative_to(REPO)), route, node.name,
                        bool(_GUARDED.search(body))))
    return out


def test_the_detector_finds_the_logins_it_is_supposed_to():
    """Guards the rest against passing because it found nothing. The Pydantic
    case is named explicitly: missing it is how the Controller's console login
    went unexamined the first time."""
    rows = _password_routes()
    assert len(rows) >= 20, "only %d password routes found" % len(rows)
    found = {(f, r) for f, r, _, _ in rows}
    for must in [("idp/app.py", "/login"),
                 ("apps/slep/backend/app.py", "/login"),
                 ("apps/connect/backend/app.py", "/api/login"),
                 ("apps/controller/backend/portal_app.py", "/login"),
                 ("apps/controller/webgui/server.py", "/api/login")]:
        assert must in found, "the detector missed %s" % (must,)


def test_every_unauthenticated_password_route_is_in_the_inventory():
    """The guard that would have caught Connect. A new login endpoint fails here
    until somebody records which key an attacker cannot route around."""
    open_routes = {(f, r) for f, r, _, g in _password_routes() if not g}
    undeclared = open_routes - set(DEFENCES)
    assert not undeclared, (
        "these password routes are reachable without a session and name no "
        "brute-force defence:\n  " + "\n  ".join(
            "%s  %s" % x for x in sorted(undeclared)) +
        "\n\nAdd each to DEFENCES with the key an attacker cannot route around "
        "(a per-username counter, a global backstop, or the socket peer), and a "
        "test in that component's suite. 'It has a throttle' is not enough — "
        "Connect had one, keyed on a header the caller chose.")


def test_the_inventory_has_no_rows_for_routes_that_are_gone():
    """A stale row is a defence nobody is checking, and it makes the inventory
    read as more complete than it is."""
    all_routes = {(f, r) for f, r, _, _ in _password_routes()}
    stale = set(DEFENCES) - all_routes
    assert not stale, "DEFENCES names routes that no longer exist: %s" % sorted(stale)


def test_no_inventory_row_is_left_blank():
    """The row is the reasoning. An empty one is a checkbox."""
    thin = [k for k, v in DEFENCES.items() if len((v or "").split()) < 5]
    assert not thin, "these rows say nothing useful: %s" % thin


def test_the_authenticated_password_routes_really_are_authenticated():
    """The other side of the split: the ~20 routes this test EXCLUDES are
    excluded because they need a session. If the guard pattern ever stops
    matching, they would silently join the unauthenticated set and the
    inventory test above would start failing loudly — which is the intent. This
    asserts the split is not degenerate in the other direction."""
    rows = _password_routes()
    guarded = [r for r in rows if r[3]]
    assert len(guarded) >= 15, (
        "only %d of %d password routes look authenticated — the guard pattern "
        "has probably stopped matching" % (len(guarded), len(rows)))
