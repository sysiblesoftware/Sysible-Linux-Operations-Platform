"""The portal header's fixed-size boxes must stay square at any window width.

REPORTED, a second time and against a different page: "this glyph still isn't
fixed on the platform". The first report -- "in SLOP Admin panel the glyph is
malformed when making the browser window skinny" -- was fixed in idp/app.py, and
that fix was scoped to the Administration header. The portal has its own copy of
the same header and kept the fault.

A flex item's default flex-shrink is 1, and shrinking happens on the MAIN axis
only, so when .brand runs out of width the 34x34 mark loses width while
align-items:center holds its height at 34. It draws as a tall narrow sliver with
the arches squeezed inside, which is the malformation. The theme button is the
same: a fixed 34x34 box in the same row.

Measured in Chromium on portal/style.css, before the fix:

    1200px   mark 34.0x34.0   theme-btn 34.0x34.0
     700px   mark 27.1x34.0   theme-btn 28.4x34.0
     520px   mark 13.5x34.0   theme-btn 28.4x34.0
     320px   mark 13.5x34.0   theme-btn 28.4x34.0

and after it, 34.0x34.0 for both at every width from 1200 down to 320.
"""
import re
from pathlib import Path

import pytest

CSS = (Path(__file__).resolve().parents[1] / "portal" / "style.css").read_text(encoding="utf-8")


def _rule(selector: str) -> str:
    """The declarations of the first rule whose selector list starts with this."""
    m = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", CSS)
    assert m, f"no rule for {selector!r} in portal/style.css"
    return m.group(1)


@pytest.mark.parametrize("selector", [".mark", ".theme-btn"])
def test_a_fixed_size_box_is_not_the_rows_slack(selector):
    decls = _rule(selector)
    assert re.search(r"flex:\s*none", decls), (
        f"{selector} can be shrunk by its flex row again, so it draws as a tall "
        f"narrow sliver when the window is narrow. Declarations: {decls.strip()!r}")


def test_the_text_is_what_gives_way_instead():
    """Pinning the mark only helps if something else can yield; otherwise the row
    simply overflows."""
    decls = _rule(".brand-text")
    assert re.search(r"min-width:\s*0", decls), (
        "the brand text cannot shrink or wrap, so pinning the mark pushes the "
        f"header wider than the window instead. Declarations: {decls.strip()!r}")


def test_the_mark_is_still_square_in_the_markup():
    """The CSS fix assumes a square box. A non-square one would need different
    treatment and this test would be guarding the wrong thing."""
    html = (Path(__file__).resolve().parents[1] / "portal" / "index.html").read_text(encoding="utf-8")
    m = re.search(r'<svg class="mark" width="(\d+)" height="(\d+)"', html)
    assert m, "the portal mark is no longer an svg with explicit width/height"
    assert m.group(1) == m.group(2), f"the mark is {m.group(1)}x{m.group(2)}, not square"
