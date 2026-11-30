"""The Administration header's mark must stay square at any window width.

Reported: "In SLOP Admin panel the glyph is malformed when making the browser
window skinny."

The header is `.brand`, a flex row holding a 34x34 svg and the words "Sysible
Linux Operations Platform". A flex item's default flex-shrink is 1, so once the
card is narrower than that text needs, the svg is the only thing that can yield
-- and shrinking happens on the MAIN axis only, so its width came down while
align-items:center held its height at 34. Measured on the shipped stylesheet
before the fix:

    1200px -> 34.0 x 34.0      380px -> 27.0 x 34.0
     480px -> 34.0 x 34.0      320px -> 20.9 x 34.0

which draws the rounded chip as a tall narrow rectangle with the arches squeezed
inside it. `flex:none` pins it and the text wraps instead, which is what a flex
row with a fixed badge and wrappable text should do.

Driven in a real browser against the REAL _CSS and _MARK pulled out of app.py,
because the bug is a computed layout and nothing about the source text shows it.
"""
import re
import pathlib

import pytest

from _browser import chromium_path

APP = pathlib.Path(__file__).resolve().parents[1] / "app.py"

# Below these the chip was visibly deformed; 320 is a small phone in portrait.
WIDTHS = (1200, 700, 480, 380, 320)


def _page_html():
    src = APP.read_text()
    css = src.split('_CSS = """', 1)[1].split('"""', 1)[0]
    m = re.search(r"_MARK = \(\n(.*?)\n\)\n", src, re.S)
    assert m, "could not find _MARK in app.py"
    mark = "".join(re.findall(r"'(.*?)'\n?", m.group(1)))
    assert "<svg" in mark and 'class="mark"' in mark, mark[:200]
    return (
        "<!doctype html><html><head><meta charset=utf-8>"
        f"<style>{css}</style></head><body><div class=bg></div>"
        "<div class='card wide'><div class=brand>" + mark +
        "<div class=brand-text>Sysible <b>Linux Operations Platform</b></div>"
        "</div></div></body></html>"
    )


@pytest.fixture(scope="module")
def boxes(tmp_path_factory):
    """The mark's rendered box at each width, from a real browser."""
    pw = pytest.importorskip("playwright.sync_api")
    page_file = tmp_path_factory.mktemp("brand") / "brand.html"
    page_file.write_text(_page_html())
    out = {}
    with pw.sync_playwright() as p:
        exe = chromium_path()
        try:
            browser = p.chromium.launch(
                args=["--no-sandbox"], **({"executable_path": exe} if exe else {}))
        except Exception as e:                       # no browser on this machine
            pytest.skip(f"no chromium to drive: {e}")
        try:
            for w in WIDTHS:
                pg = browser.new_page(viewport={"width": w, "height": 260})
                pg.goto(page_file.as_uri())
                box = pg.query_selector("svg.mark").bounding_box()
                out[w] = (box["width"], box["height"])
                pg.close()
        finally:
            browser.close()
    return out


def test_the_mark_is_square_at_every_width(boxes):
    bad = {w: wh for w, wh in boxes.items() if abs(wh[0] - wh[1]) > 0.5}
    assert not bad, (
        "the mark is not square at: "
        + ", ".join(f"{w}px -> {wh[0]:.1f}x{wh[1]:.1f}" for w, wh in bad.items())
        + " — it is being used as the flex row's slack again")


def test_it_does_not_shrink_as_the_window_narrows(boxes):
    """Square but half the size would also be wrong: the chip is a fixed badge."""
    widest = boxes[max(WIDTHS)][0]
    small = {w: wh for w, wh in boxes.items() if wh[0] < widest - 0.5}
    assert not small, (
        f"the mark shrank below its {widest:.0f}px size at: "
        + ", ".join(f"{w}px -> {wh[0]:.1f}" for w, wh in small.items()))


def test_the_rule_is_scoped_so_it_cannot_hit_the_job_table():
    """`.mark` is also a job-table cell class (.job-done .d .mark). An unscoped
    rule here would quietly change that table's layout instead."""
    css = APP.read_text().split('_CSS = """', 1)[1].split('"""', 1)[0]
    # NOT by stripping whitespace: that turns ".brand .mark" into ".brand.mark",
    # a different selector entirely, and the first draft of this assertion failed
    # on a correct stylesheet because of it.
    assert re.search(r"\.brand\s+\.mark\s*\{[^}]*flex\s*:\s*none", css), \
        "the mark is not pinned, or the rule is not scoped to .brand"
