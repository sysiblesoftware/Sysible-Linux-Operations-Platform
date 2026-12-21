"""The diagram is drawn in the Sysible colours, not in colours of its own.

Asked for as "is there a way that we can make the icons in the sysible color
scheme?" -- against a canvas of indigo, magenta, fuchsia and rose, which told
the sixteen kinds apart and looked like nothing else in the product.

The platform has one palette, portal/brand/tokens.json, and
tests/test_the_platform_is_one_palette.py in the repository root pins five
surfaces to it. The Visualizer is NOT one of those five -- nor are Flashback
and Baseline, the same three consoles that until recently had no theme toggle
either -- so its stylesheet has never been held to the tokens. This does not
fix that; it holds the DRAWING to them, which is the part somebody exports and
puts in a document with the rest of the product's screenshots.

What is pinned here:

  * the anchor of each family is the token itself, exactly -- a server is the
    Sysible green, a firewall is the red, a database is the amber;
  * the canvas paints the brand's own ground, so an export is not a different
    colour from the console it came out of;
  * and the GROUPING, by channel rather than by exact value, so that nudging a
    shade does not fail this but moving a kind into the wrong family does.

The one colour here that is not a platform token is the network blue: there is
no blue in tokens.json at all. It is `--accent2` from the Visualizer's own
stylesheet, which is where the console already took it from, and it is pinned
to that rather than to the brand file so the two cannot drift apart.

Run: pytest visualizer/tests/
"""
import json
import pathlib
import re

import pytest

HERE = pathlib.Path(__file__).resolve().parents[1]
REPO = HERE.parent
UI = (HERE / "backend" / "ui.py").read_text(encoding="utf-8")
TOKENS = {k: v["value"].lower() for k, v in
          json.loads((REPO / "portal" / "brand" / "tokens.json")
                     .read_text(encoding="utf-8"))["tokens"].items()}


def _palette(name):
    block = UI[UI.index("const %s = {" % name):]
    block = block[:block.index("};")]
    out = {k: v.lower() for k, v in
           re.findall(r"(\w+):\s*\{ fill: '(?:#\w+)', stroke: '(#\w+)'", block)}
    loose = dict(re.findall(r"(paper|line|lineOn|chip|chipText): '(#\w+)'", block))
    out.update({k: v.lower() for k, v in loose.items()})
    assert len(out) > 16, f"{name} did not parse: {sorted(out)}"
    return out


DARK = _palette("DINK_DARK")
LIGHT = _palette("DINK_LIGHT")

# The console's own secondary, for the network family. Not a platform token --
# tokens.json has no blue at all.
ACCENT2 = re.search(r"--accent2:(#\w+)", UI).group(1).lower()

FAMILIES = {
    "compute": ("server", "workstation", "hypervisor", "vm", "container",
                "service"),
    "network": ("router", "switch", "balancer"),
    "data": ("store", "storage"),
    "security": ("firewall",),
    "outside": ("cloud", "user"),
}


def _rgb(h):
    n = int(h[1:], 16)
    return (n >> 16 & 255, n >> 8 & 255, n & 255)


@pytest.mark.parametrize("kind,token", [
    ("server", "--accent"),      # Sysible green
    ("firewall", "--red"),
    ("store", "--amber"),
])
def test_each_family_is_anchored_on_the_token_itself(kind, token):
    assert DARK[kind] == TOKENS[token], (
        f"{kind} is {DARK[kind]}, not the brand {token} {TOKENS[token]}")


def test_the_network_family_is_the_consoles_own_blue():
    assert DARK["router"] == ACCENT2, (
        f"the router is {DARK['router']}, not the console's --accent2 {ACCENT2}")


def test_the_canvas_paints_the_brands_ground():
    """An export that is a different colour from the console it came out of is
    a screenshot that does not match the rest of the product."""
    assert DARK["paper"] == TOKENS["--bg"], (
        f"the dark canvas is {DARK['paper']}, not --bg {TOKENS['--bg']}")


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_compute_is_green_network_is_blue_security_is_red(theme):
    """By channel, not by value: a shade can be nudged without failing this,
    but a kind cannot be moved into the wrong family."""
    pal = DARK if theme == "dark" else LIGHT
    for kind in FAMILIES["compute"]:
        r, g, b = _rgb(pal[kind])
        assert g > r and g > b, f"{theme}: {kind} is {pal[kind]}, which is not green"
    for kind in FAMILIES["network"]:
        r, g, b = _rgb(pal[kind])
        assert b > r and b > g, f"{theme}: {kind} is {pal[kind]}, which is not blue"
    for kind in FAMILIES["security"]:
        r, g, b = _rgb(pal[kind])
        assert r > g and r > b, f"{theme}: {kind} is {pal[kind]}, which is not red"
    for kind in FAMILIES["data"]:
        r, g, b = _rgb(pal[kind])
        assert r > b and g > b, f"{theme}: {kind} is {pal[kind]}, which is not amber"


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_what_is_outside_the_fleet_is_grey(theme):
    """A cloud and a person are not part of the estate, and a colour would
    claim they were."""
    pal = DARK if theme == "dark" else LIGHT
    for kind in FAMILIES["outside"]:
        r, g, b = _rgb(pal[kind])
        assert max(r, g, b) - min(r, g, b) < 40, (
            f"{theme}: {kind} is {pal[kind]}, which is a colour, not a grey")


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_selection_is_the_brand_accent(theme):
    """Chosen things are marked in the green the rest of the console marks
    things with, not in a blue that belongs to the network family."""
    pal = DARK if theme == "dark" else LIGHT
    r, g, b = _rgb(pal["lineOn"])
    assert g > r and g > b, f"{theme}: the selection colour {pal['lineOn']} is not green"
