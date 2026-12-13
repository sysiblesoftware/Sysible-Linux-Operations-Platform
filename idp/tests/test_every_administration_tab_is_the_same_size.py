"""Every tab on Administration is the same size as every other tab.

Reported with a screenshot: the strip read as a ragged sentence, not a row of
tabs. Each tab was sized to its own label, so "Apps" was about a third the width
of "Software & services", and once the row wrapped the second line began
wherever the first happened to run out. "Your account" then sat apart again at
its own smaller size, pushed right by margin-left:auto.

The strip is a grid of equal columns now. It still wraps, the widest label still
sets the floor so nothing breaks mid-label, and "Your account" still reads as a
different KIND of destination -- by colour, which is what carried that meaning
worth keeping, rather than by being a different size.

MEASURED, not asserted from the stylesheet: a grid whose items are equal in the
CSS can still render unequal if one of them carries something the others do not,
and the updates badge is exactly such a thing.

Run: pytest idp/tests/test_every_administration_tab_is_the_same_size.py
"""
import importlib
import os
import sys
import threading
import time
import warnings

import pytest

from _browser import chromium_path

warnings.filterwarnings("ignore")
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

ADMIN_PW = "adminpassword123"
PORT = 8809
# Every section, plus the page the screenshot was taken on.
PAGES = ("/admin", "/admin/access", "/admin/apps", "/admin/settings",
         "/admin/tls", "/admin/updates")


@pytest.fixture(scope="module")
def served(tmp_path_factory):
    """The real IdP, on a port of its own."""
    uvicorn = pytest.importorskip("uvicorn")
    tmp_path = tmp_path_factory.mktemp("idp-tabs")
    os.environ.update(
        SLOP_DATA_DIR=str(tmp_path), SLOP_DB_PATH=str(tmp_path / "idp.db"),
        SLOP_ADMIN_USER="admin", SLOP_ADMIN_PASSWORD=ADMIN_PW,
        SLOP_ADMIN_FORCE_CHANGE="0", SLOP_ALLOW_INSECURE_COOKIE="1",
    )
    import app as m
    m = importlib.reload(m)
    m.updates.status = lambda *a, **k: ({"apps": [], "job": None}, None)
    m.updates.job = lambda *a, **k: ({"job": None}, None)
    m.updates.configured = lambda: True

    cfg = uvicorn.Config(m.app, host="127.0.0.1", port=PORT, log_level="error")
    server = uvicorn.Server(cfg)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.1)
    assert server.started, "test server did not come up"
    try:
        yield f"http://127.0.0.1:{PORT}"
    finally:
        server.should_exit = True
        t.join(timeout=10)


def _measure(served, path, width):
    """Every tab's rendered box on `path`, at a window `width` px wide."""
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    chrome = chromium_path()
    with sync_playwright() as p:
        try:
            b = p.chromium.launch(**({"executable_path": chrome} if chrome else {}))
        except Exception as e:
            pytest.skip(f"no chromium to drive ({e})")
        pg = b.new_page(viewport={"width": width, "height": 900})
        pg.goto(f"{served}/login", wait_until="domcontentloaded")
        pg.fill("input[name=username]", "admin")
        pg.fill("input[name=password]", ADMIN_PW)
        pg.click("form button[type=submit]")
        pg.wait_for_timeout(300)
        pg.goto(f"{served}{path}", wait_until="domcontentloaded")
        pg.wait_for_selector("nav.anav a")
        boxes = pg.evaluate(
            "() => [...document.querySelectorAll('nav.anav a')].map(a => {"
            "  const r = a.getBoundingClientRect();"
            "  return {text: a.textContent.trim(), w: Math.round(r.width),"
            "          h: Math.round(r.height), top: Math.round(r.top)};"
            "})")
        pg.close()
        b.close()
    assert boxes, f"no tabs rendered on {path}"
    return boxes


@pytest.mark.parametrize("path", PAGES)
def test_every_tab_has_the_same_width(served, path):
    boxes = _measure(served, path, 1280)
    widths = {b["w"] for b in boxes}
    assert len(widths) == 1, (
        f"{path}: tabs are {sorted(widths)} px wide — "
        + ", ".join(f"{b['text']}={b['w']}" for b in boxes))


@pytest.mark.parametrize("path", PAGES)
def test_every_tab_has_the_same_height(served, path):
    """Dimensions, plural. 'Your account' was a smaller font in the same strip,
    so it was a shorter box even when it was as wide as the rest."""
    boxes = _measure(served, path, 1280)
    heights = {b["h"] for b in boxes}
    assert len(heights) == 1, (
        f"{path}: tabs are {sorted(heights)} px tall — "
        + ", ".join(f"{b['text']}={b['h']}" for b in boxes))


@pytest.mark.parametrize("width", [1920, 1280, 1024, 820, 600])
def test_they_stay_equal_at_every_window_size(served, width):
    """Including the widths where the strip wraps, which is where sizing each
    tab to its label looked worst."""
    boxes = _measure(served, "/admin/access", width)
    widths = {b["w"] for b in boxes}
    assert len(widths) == 1, (
        f"at {width}px: {sorted(widths)} — "
        + ", ".join(f"{b['text']}={b['w']}" for b in boxes))


def test_your_account_is_the_same_box_as_a_section(served):
    """It is a different KIND of link and stays visually distinct, but not by
    being a different size."""
    boxes = _measure(served, "/admin/access", 1280)
    mine = [b for b in boxes if "Your account" in b["text"]]
    assert mine, "Your account left the strip entirely"
    others = [b for b in boxes if b not in mine]
    assert mine[0]["w"] == others[0]["w"] and mine[0]["h"] == others[0]["h"]


def test_the_updates_badge_does_not_widen_its_tab(served):
    """The badge rides the Software & services tab. Hidden it must take no
    space, and showing it must not make that one tab wider than the others --
    which is the one way a grid of equal columns can still come out ragged."""
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    chrome = chromium_path()
    with sync_playwright() as p:
        try:
            b = p.chromium.launch(**({"executable_path": chrome} if chrome else {}))
        except Exception as e:
            pytest.skip(f"no chromium to drive ({e})")
        pg = b.new_page(viewport={"width": 1280, "height": 900})
        pg.goto(f"{served}/login", wait_until="domcontentloaded")
        pg.fill("input[name=username]", "admin")
        pg.fill("input[name=password]", ADMIN_PW)
        pg.click("form button[type=submit]")
        pg.wait_for_timeout(300)
        pg.goto(f"{served}/admin/access", wait_until="domcontentloaded")
        pg.wait_for_selector("nav.anav a")
        pg.evaluate("() => {const n = document.getElementById('updn');"
                    "if (n) { n.hidden = false; n.textContent = '12'; }}")
        pg.wait_for_timeout(100)
        widths = pg.evaluate(
            "() => [...document.querySelectorAll('nav.anav a')]"
            ".map(a => Math.round(a.getBoundingClientRect().width))")
        pg.close()
        b.close()
    assert len(set(widths)) == 1, f"the badge made its tab a different width: {widths}"


def test_a_label_is_never_broken_across_lines(served):
    """The floor exists so the longest label fits on one line. A tab two lines
    tall is the raggedness this replaced, wearing a different hat."""
    boxes = _measure(served, "/admin/access", 1024)
    one_line = min(b["h"] for b in boxes)
    assert all(b["h"] == one_line for b in boxes), \
        "a label wrapped inside its tab: " + ", ".join(
            f"{b['text']}={b['h']}px" for b in boxes)
