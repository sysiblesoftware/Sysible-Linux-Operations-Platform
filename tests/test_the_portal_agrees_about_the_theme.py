"""Switching the theme on one screen switches it on the others.

Reported as "if I choose dark mode on one screen it's different on another".

Behind the SLOP gateway every console is served from the SAME ORIGIN, so they
share one localStorage; agreeing is a matter of reading and writing the same
key. tests/test_the_theme_is_one_setting.py pins that key and the script that
applies it. What it could not pin, until the check was widened, was the PORTAL:
it kept its own "slop-theme" and never read "sysible-theme", so the front door
and every app behind it disagreed, in both directions.

This drives the shipping portal in a real browser, on one origin, and checks
the two halves that matter: what it writes when you click, and whether a second
screen already open notices.
"""
import functools
import http.server
import os
import socket
import threading

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORTAL = os.path.join(REPO, "portal")


def _playwright():
    try:
        import playwright.sync_api  # noqa: F401
        return True
    except ImportError:
        return False


pytestmark = pytest.mark.skipif(not _playwright(), reason="playwright is not installed")


@pytest.fixture(scope="module")
def portal():
    """The real portal directory, on one origin. A plain static server: the
    portal is static files, and the question here is about localStorage, which
    needs an origin and nothing else."""
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=PORTAL)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield "http://127.0.0.1:%d/" % srv.server_address[1]
    finally:
        srv.shutdown()


@pytest.fixture(scope="module")
def browser():
    # THE PATH, NOT THE MODULE. `from tests.conftest import ...` resolved to
    # updater/tests/conftest.py in a whole-repo run -- this repo has several
    # directories called `tests`, and whichever one is imported first owns the
    # name. The symptom was four ImportErrors in THIS file whenever the suite
    # ran as a whole, and four passes whenever it ran alone.
    #
    # The repo's own conftest already exports the resolved path through the
    # environment, which is the contract every other suite here uses, so there
    # is nothing to import.
    path = (os.environ.get("SYSIBLE_TEST_CHROMIUM") or "").strip()
    if not path or not os.access(path, os.X_OK):
        pytest.skip("no chromium to drive")
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch(executable_path=path, args=["--no-sandbox"])
        yield b
        b.close()


def _theme(pg):
    return pg.evaluate("() => document.documentElement.getAttribute('data-theme')")


def test_the_portal_writes_the_key_the_apps_read(browser, portal):
    ctx = browser.new_context()
    pg = ctx.new_page()
    pg.goto(portal, wait_until="networkidle")
    pg.click("#theme")
    pg.wait_for_function("() => localStorage.getItem('sysible-theme') !== null")
    keys = pg.evaluate("() => ({shared: localStorage.getItem('sysible-theme'),"
                       " legacy: localStorage.getItem('slop-theme')})")
    assert keys["shared"] in ("light", "dark"), keys
    assert keys["shared"] == _theme(pg)
    assert keys["legacy"] is None, (
        "the portal still keeps its own slop-theme key, so the apps cannot see "
        "what it chose")
    ctx.close()


def test_the_portal_honours_a_choice_made_in_an_app(browser, portal):
    """The other direction: an app wrote the key before the portal loaded."""
    for want in ("light", "dark"):
        ctx = browser.new_context()
        pg = ctx.new_page()
        pg.goto(portal, wait_until="domcontentloaded")
        pg.evaluate("t => localStorage.setItem('sysible-theme', t)", want)
        pg.reload(wait_until="domcontentloaded")
        assert _theme(pg) == want, (
            f"an app chose {want} and the portal came up {_theme(pg)}")
        ctx.close()


def test_nobody_loses_the_theme_they_had_already_picked(browser, portal):
    """"slop-theme" is one of the three keys the shared script migrates, so a
    choice made in the portal before this change is carried forward."""
    ctx = browser.new_context()
    pg = ctx.new_page()
    pg.goto(portal, wait_until="domcontentloaded")
    pg.evaluate("() => { localStorage.clear(); localStorage.setItem('slop-theme', 'light'); }")
    pg.reload(wait_until="domcontentloaded")
    assert _theme(pg) == "light", "an old portal choice was thrown away"
    assert pg.evaluate("() => localStorage.getItem('sysible-theme')") == "light", (
        "it was honoured but not carried forward, so it will be lost next time")
    ctx.close()


def test_a_screen_that_is_already_open_follows(browser, portal):
    """The complaint exactly: two screens, one origin, change it on one. The
    shared script listens for `storage`, which is what makes the OTHER screen
    repaint without being reloaded."""
    ctx = browser.new_context()
    a, b = ctx.new_page(), ctx.new_page()
    a.goto(portal, wait_until="networkidle")
    b.goto(portal, wait_until="networkidle")
    start = _theme(b)
    a.click("#theme")
    b.wait_for_function("s => document.documentElement.getAttribute('data-theme') !== s",
                        arg=start)
    assert _theme(b) == _theme(a) != start, (
        f"one screen is {_theme(a)} and the other is {_theme(b)}")
    ctx.close()
