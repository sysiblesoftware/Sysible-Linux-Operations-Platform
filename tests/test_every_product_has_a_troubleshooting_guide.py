"""Every product documents the faults it is known to produce.

Asked for after a run of them: "you've seen a bunch of errors since we started
putting this software together. There should be an extensive troubleshooting
section of each product."

The material was already in the repository and in the wrong place for an
operator: the test suite records the symptom verbatim -- "Reported as 'I have
turned on the firewall multiple times but it's still...'", "Finished WITH
PROBLEMS", "Username for 'https://github.com':" -- because each fix was written
against the report that caused it. Those docstrings are authoritative, since a
test fails if the behaviour they describe regresses, and invisible, since
nobody reading a console goes looking in `tests/`.

So these guides are keyed on the MESSAGE, not on the fix. What this file
guards is only that they exist, stay linked, and do not rot into a set of
headings with no commands in them.

Run: pytest tests/test_every_product_has_a_troubleshooting_guide.py
"""
import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]

GUIDES = {
    "slop": ROOT / "docs" / "TROUBLESHOOTING.md",
    "controller": ROOT / "apps" / "controller" / "docs" / "TROUBLESHOOTING.md",
    "slep": ROOT / "apps" / "slep" / "docs" / "TROUBLESHOOTING.md",
    "connect": ROOT / "apps" / "connect" / "docs" / "TROUBLESHOOTING.md",
}

# Where an operator starts reading. Each must point at the guide for its product.
ENTRY_POINTS = (
    ROOT / "README.md",
    ROOT / "apps" / "controller" / "docs" / "GUIDE.md",
    ROOT / "apps" / "slep" / "docs" / "GUIDE.md",
    ROOT / "apps" / "slep" / "README.md",
    ROOT / "apps" / "connect" / "README.md",
)


@pytest.mark.parametrize("product", sorted(GUIDES))
def test_the_product_has_one(product):
    assert GUIDES[product].exists(), f"{product} has no troubleshooting guide"


@pytest.mark.parametrize("product", sorted(GUIDES))
def test_it_is_keyed_on_symptoms_and_carries_commands(product):
    """A page of headings with nothing to run is a table of contents, not help."""
    text = GUIDES[product].read_text(encoding="utf-8")
    assert len(text) > 2000, f"{product}: too thin to be a troubleshooting guide"
    assert text.count("###") >= 8, f"{product}: only {text.count('###')} entries"
    assert text.count("```") >= 4, f"{product}: almost nothing to run"


@pytest.mark.parametrize("product", sorted(GUIDES))
def test_it_tells_you_what_to_attach_when_asking_for_help(product):
    text = GUIDES[product].read_text(encoding="utf-8").lower()
    assert "attach" in text or "what to attach" in text, \
        f"{product}: does not say what to send when the guide runs out"


@pytest.mark.parametrize("path", [p for p in ENTRY_POINTS], ids=lambda p: p.name)
def test_the_front_door_points_at_it(path):
    assert "TROUBLESHOOTING" in path.read_text(encoding="utf-8"), \
        f"{path.relative_to(ROOT)} never mentions troubleshooting, so nobody finds it"


@pytest.mark.parametrize("product", sorted(GUIDES))
def test_every_link_in_it_resolves(product):
    """A broken link in a troubleshooting guide is worse than no link: it is
    read by someone who is already stuck."""
    p = GUIDES[product]
    broken = []
    for m in re.finditer(r"\[[^\]]+\]\(([^)]+)\)", p.read_text(encoding="utf-8")):
        target = m.group(1)
        if target.startswith(("http://", "https://", "#", "mailto:")):
            continue
        if not (p.parent / target.split("#")[0]).resolve().exists():
            broken.append(target)
    assert not broken, f"{product}: {broken}"


def test_each_guide_reaches_the_others():
    """One fault often spans two products -- a Controller certificate is what
    stops SLEP enrolling and what Connect refuses to trust."""
    for product, path in GUIDES.items():
        text = path.read_text(encoding="utf-8")
        # A link to ANOTHER guide is a relative path; a bare filename would be
        # this one. (The first version of this stripped one occurrence and
        # demanded a second, which fails on a guide that correctly links out
        # exactly once.)
        assert "/TROUBLESHOOTING.md" in text, \
            f"{product} is a dead end: it links to no other product's guide"
