"""The light/dark icon is drawn, not typed.

Reported three times as "the glyph is still messed up". The button rendered
U+2600 (BLACK SUN WITH RAYS) and U+263E (LAST QUARTER MOON) as TEXT, in a stack
of -apple-system / BlinkMacSystemFont / Segoe UI / Roboto / Helvetica / Arial --
not one of which contains the astronomical block. Every browser therefore
substituted whatever symbol font it had, with that font's weight, hinting and
metrics. Measured in Chromium: the moon's box came out 13.5 x 17 inside a 34 x 34
button -- taller than wide, nothing like the sun it alternates with.

And there was no centring: width/height with no flex leaves the glyph sitting
wherever its baseline falls, low and left of middle.

Two earlier fixes went at the button box (flex: none, fixed dimensions) and
neither could possibly have worked, because the cause was the font, not the box.
An inline SVG has no font dependency and exact geometry: verified at 16 x 16,
centred to 0.0px on both axes, in both themes.
"""
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import app as idp  # noqa: E402


@pytest.fixture(scope="module")
def page() -> str:
    return idp._page("Administration", "<h1>x</h1>")


def test_no_astronomical_glyph_is_rendered_as_text(page):
    """U+2600 / U+263E / U+2601 and the emoji moons: none of them belong in UI
    chrome served to a browser whose fonts we do not control."""
    for cp in ("☀", "☾", "☽", "\U0001f319", "☁"):
        assert cp not in page, f"U+{ord(cp):04X} is back in the page as text"
    for ent in ("&#9728;", "&#9790;", "&#9789;"):
        assert ent not in page, f"{ent} is back in the page as an entity"


def test_the_button_holds_two_inline_svgs(page):
    m = re.search(r"<button class=theme-btn.*?</button>", page, re.S)
    assert m, "no theme button in the page"
    btn = m.group(0)
    assert btn.count("<svg") == 2, btn[:300]
    assert "i-sun" in btn and "i-moon" in btn, btn[:300]


def test_the_icon_is_chosen_by_css_from_the_theme_attribute(page):
    """Both icons ship in the markup so the correct one is right before any script
    runs -- and so the toggle needs no DOM writing, which is what used to wipe them."""
    assert ".theme-btn .i-moon{display:none}" in page
    assert ':root[data-theme="light"] .theme-btn .i-sun{display:none}' in page
    assert ':root[data-theme="light"] .theme-btn .i-moon{display:block}' in page


def test_the_button_centres_its_icon(page):
    """The other half of the bug. A 16px icon in a 34px box needs centring or it
    sits on the baseline, which is where the old glyph was."""
    m = re.search(r"\.theme-btn\{[^}]*\}", page, re.S)
    assert m, "no .theme-btn rule"
    rule = m.group(0)
    assert "display:inline-flex" in rule, rule
    assert "align-items:center" in rule and "justify-content:center" in rule, rule


def test_the_icon_has_an_explicit_square_size(page):
    assert ".theme-btn svg{width:16px;height:16px;display:block;flex:none}" in page


def test_the_toggle_never_writes_the_buttons_contents(page):
    """`b.textContent = ...` would delete both SVGs the first time it ran."""
    m = re.search(r"getElementById\('theme'\).*?</script>", page, re.S)
    assert m, "no toggle script"
    script = m.group(0)
    assert "textContent" not in script, script[:300]
    assert "innerHTML" not in script, script[:300]
    assert "sysibleTheme.set" in script, "the toggle no longer sets the theme"
