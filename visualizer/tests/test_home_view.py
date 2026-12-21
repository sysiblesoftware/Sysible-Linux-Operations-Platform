"""Visualizer opens on a chooser, not a tab strip with something bolted to the end.

Fleet Topology was a fifth .tab in the app row, pushed right with margin-left:auto.
It was reported as looking like an afterthought twice: once as bare text, and again
after I gave it a border and an icon — because the problem was never how the pill
was painted. "Activity for one more app" was the only shape on offer, and topology
is not that. It supersedes tests/test_topology_control_is_a_control.py, which
guarded the pill.

The three views are peers. Activity owns the app tabs; topology and logs have no
apps, so they do not appear in that row at all.
"""
import re
from pathlib import Path


SRC = (Path(__file__).resolve().parents[1] / "backend" / "ui.py").read_text(encoding="utf-8")


def fn(name: str) -> str:
    """One JS function's body, from its `function` line to the `}` in column 0.

    Slicing "from this function to the next one" by name broke the moment a
    function moved, and slicing to a comment banner found the banner in the
    stylesheet 2,000 lines earlier. The closing brace is the function's own
    boundary and moves with it."""
    i = SRC.index(name)
    j = SRC.index("\n}", i)
    return SRC[i:j + 2]


_HIDE_ALL = fn("function hideAllViews")


def test_the_pill_is_gone_not_restyled():
    assert ".tab.topo" not in SRC, "Fleet Topology is a tab again"
    assert "margin-left:auto" not in SRC.split("_JS")[0].split(".tabs{")[-1][:400], \
        "something is still being shoved to the end of the tab row"


def test_the_home_view_offers_every_view():
    block = fn("function showHome")
    for name in ("Activity", "Fleet Topology", "Logs"):
        assert f"'{name}'" in block, f"{name} is not offered on the home view"
    assert SRC.count("class=home-grid") == 1


def test_the_app_tabs_belong_to_activity():
    """They are Activity's tabs. Showing them beside a topology map says the map is
    one app's view of the world, which is the confusion this replaced."""
    sel = SRC[SRC.index("function select(key)"):SRC.index("async function load()")]
    assert "$('#tabs').hidden=isTopo" in sel, "the app tabs stay up during topology"
    home = fn("function showHome")
    # Hidden via hideAllViews() rather than a line of its own: see
    # test_one_list_hides_every_pane below for why that list exists at all.
    assert "hideAllViews()" in home, "the app tabs are up on the home view"
    assert "'#tabs'" in _HIDE_ALL, "hideAllViews does not hide the app tabs"


def test_there_is_a_way_back():
    assert "id=home-btn" in SRC and "All views" in SRC
    assert "$('#home-btn').onclick=showHome" in SRC


def test_every_view_is_hidden_on_the_home_view():
    """A pane left behind would render underneath the chooser."""
    home = fn("function showHome")
    assert "hideAllViews()" in home, "the home view does not clear the other panes"
    assert "topoAuto(false)" in home, "topology keeps polling from the home view"
    assert "stopLogFollow()" in home, "the log keeps polling from the home view"


def test_one_list_hides_every_pane():
    """Every pane this console can show is hidden from ONE list.

    Each view switcher used to re-list the panes to hide, so a new pane meant
    editing four functions, and the one that was missed left the old view on
    screen underneath the new one — which is how the diagram canvas came to
    survive a jump to Activity. Adding the Logs view would have been a fifth
    place to forget.

    The panes are read out of the page markup rather than restated here, so a
    pane added to the page and not to the list fails this test instead of
    quietly becoming the next one left behind.
    """
    panes = set(re.findall(r"<div (?:class=\S+ )?id=(bar-[a-z]+|body|log|logs|topo|diag|home|crumb|tabs)\b", SRC))
    assert len(panes) >= 10, f"the page markup scan found too few panes: {sorted(panes)}"
    missing = sorted(p for p in panes if f"'#{p}'" not in _HIDE_ALL)
    assert not missing, f"hideAllViews does not hide: {missing}"


def test_every_switcher_goes_through_that_list():
    """...and nothing keeps its own copy of it."""
    for name in ("function showHome", "function select(key)",
                 "async function showDiagrams", "async function showLogs"):
        assert "hideAllViews()" in fn(name), f"{name} does not use hideAllViews"
