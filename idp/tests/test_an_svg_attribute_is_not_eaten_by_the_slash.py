"""An unquoted attribute value swallows the self-closing slash.

The theme button's sun is drawn rather than typed (0654d2b, "Draw the light/dark
icon instead of typing it"), and it shipped as:

    <circle cx=12 cy=12 r=4.2/>

An unquoted HTML attribute value is terminated by whitespace or '>' -- and NOT
by '/'. So the parser read r as the string "4.2/", the browser refused it
("<circle> attribute r: Expected length, \"4.2/\"") and the sun rendered as rays
around an empty middle. Only the LAST attribute before '/>' can be bitten, which
is why cx and cy beside it are fine.

test_module_sections.py did catch this -- it asserts the page logs no console
errors -- but that test needs a browser, and this platform's own conftest records
125 browser tests that skipped on every machine they had ever run on and were
"green" because they never executed. So the same fault is asserted here against
the SOURCE, where there is no browser to be missing and nothing to skip.

Run: pytest idp/tests/test_an_svg_attribute_is_not_eaten_by_the_slash.py
"""
import pathlib
import re

APP = (pathlib.Path(__file__).resolve().parent.parent / "app.py").read_text(
    encoding="utf-8")

# An attribute whose UNQUOTED value runs straight into '/>'. Note \s works inside
# a character class in Python's re; it does not in POSIX ERE, where it silently
# matches a literal 's' and lets spaces through.
_EATEN = re.compile(r"""[a-zA-Z-]+=[^"'\s>]+/>""")


def test_no_unquoted_attribute_absorbs_the_self_closing_slash():
    bad = _EATEN.findall(APP)
    assert bad == [], (
        "these attribute values come out with a trailing '/': %r -- quote the "
        "value, or put a space before the '/>'" % (bad,))


def test_the_suns_radius_is_a_readable_number():
    """The specific one, named, so a revert reads as itself and not as a count."""
    assert "r='4.2'" in APP or 'r="4.2"' in APP, "the sun has no readable radius"
    assert "r=4.2/>" not in APP, "the radius is the string '4.2/' again"
