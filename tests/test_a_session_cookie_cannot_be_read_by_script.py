"""Session cookies: httponly, samesite, and secure unless explicitly dev.

Three apps still issue their own session cookie — the IdP, Connect, and the
Controller's file portal. Each sets the flags correctly today, in three
different files, with no shared assertion. Losing one is a silent change:

  * without `httponly`, any script on the page can read the session. The XSS
    tests next door show the consoles escape properly, but httponly is what
    makes an XSS a defacement rather than a session theft, and the two defences
    are supposed to be independent.
  * without `samesite`, the cookie rides on cross-site requests and CSRF stops
    depending on the token at all.
  * without `secure`, it rides plain HTTP.

The CSRF cookie is deliberately NOT httponly — it is a double-submit token the
form has to read, and it is not a credential. That exception is asserted
explicitly rather than left as a hole the pattern happens to allow.
"""
import ast
import pathlib

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]

# (label, file, the cookie-name expression as it appears in the call)
COOKIES = [
    ("idp session", "idp/app.py", "COOKIE"),
    ("connect session", "apps/connect/backend/app.py", "COOKIE"),
    ("controller portal session", "apps/controller/backend/portal_app.py", "SESSION_COOKIE"),
]
# Not a credential: a double-submit token the form must read back.
CSRF = ("idp csrf", "idp/app.py", "CSRF_COOKIE")


def _set_cookie_calls(path):
    """Every set_cookie(...) call in the file, as {name_expr: {kwarg: source}}."""
    tree = ast.parse((REPO / path).read_text(encoding="utf-8"))
    out = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if not (isinstance(fn, ast.Attribute) and fn.attr == "set_cookie"):
            continue
        name = ast.unparse(node.args[0]) if node.args else ""
        out[name] = {kw.arg: ast.unparse(kw.value) for kw in node.keywords}
    return out


@pytest.mark.parametrize("label,path,cookie", COOKIES)
def test_the_session_cookie_is_httponly(label, path, cookie):
    """What stops a script reading the session. Independent of the escaping."""
    calls = _set_cookie_calls(path)
    assert cookie in calls, "%s: no set_cookie(%s, ...) found in %s" % (label, cookie, path)
    assert calls[cookie].get("httponly") == "True", (
        "%s is readable by script (httponly=%r)" % (label, calls[cookie].get("httponly")))


@pytest.mark.parametrize("label,path,cookie", COOKIES)
def test_the_session_cookie_restricts_cross_site_use(label, path, cookie):
    """Without samesite the cookie rides cross-site requests and CSRF protection
    rests entirely on the token."""
    kw = _set_cookie_calls(path)[cookie]
    assert "samesite" in kw, "%s sets no samesite" % label
    assert kw["samesite"].strip("'\"").lower() in ("lax", "strict"), (
        "%s uses samesite=%s" % (label, kw["samesite"]))


@pytest.mark.parametrize("label,path,cookie", COOKIES)
def test_the_session_cookie_is_not_unconditionally_insecure(label, path, cookie):
    """`secure` may be conditional — two of these support a plain-HTTP dev or
    proxy setup on purpose — but it must never be plain False, which would send
    the session over HTTP on a real deployment too."""
    kw = _set_cookie_calls(path)[cookie]
    assert "secure" in kw, "%s sets no secure flag at all" % label
    assert kw["secure"] != "False", (
        "%s sets secure=False outright, so the session rides plain HTTP "
        "everywhere, not just in dev" % label)


def test_the_csrf_cookie_is_the_only_readable_one_and_is_not_a_credential():
    """The one deliberate exception, asserted so it stays deliberate: a
    double-submit token the form reads back. If it ever becomes httponly the
    forms break; if a SESSION cookie ever joins it here, that is the bug."""
    label, path, cookie = CSRF
    kw = _set_cookie_calls(path)[cookie]
    assert kw.get("httponly") == "False", (
        "the CSRF cookie must stay readable — the form has to echo it")
    assert kw.get("samesite", "").strip("'\"").lower() in ("lax", "strict")
    assert "domain" not in kw, (
        "the CSRF cookie is host-only on purpose, so a sibling host cannot read it")


def test_no_other_app_has_quietly_grown_a_session_cookie():
    """A fourth app issuing its own session is a thing to notice, not to
    discover later: every app behind the gateway is supposed to take its
    identity from the gateway rather than keep one of its own."""
    known = {p for _, p, _ in COOKIES}
    found = set()
    for comp in ("idp", "updater", "baseline", "visualizer", "flashback",
                 "apps/controller", "apps/slep", "apps/connect"):
        for py in (REPO / comp).rglob("*.py"):
            if any(x in py.parts for x in ("node_modules", "tests", "__pycache__")):
                continue
            if "set_cookie" in py.read_text(encoding="utf-8", errors="replace"):
                found.add(str(py.relative_to(REPO)))
    assert found <= known, (
        "these set cookies and are not accounted for above: %s" % sorted(found - known))
