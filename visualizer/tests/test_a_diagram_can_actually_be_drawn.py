"""Drawing one, in a real browser, against the real server.

The editor is ~630 lines of JavaScript inside a Python string. Nothing about
that is checked by importing a module: a typo in a handler, a bad coordinate
conversion or an event wired to an element that does not exist all load
perfectly and simply do nothing when clicked. The API tests beside this file
prove the store is right and prove nothing at all about whether a shape can be
placed on a canvas.

So this drives it: start uvicorn, open the console in Chromium, click through
the whole loop an operator actually performs -- make a diagram, add shapes,
move one, join two, label them, save, reload, and export -- and assert on what
ends up in the DOM, in the database and in the downloaded file.

Any page error is a failure. A console that throws on load still renders, and
every assertion about "the shape is there" would pass against a page where
nothing else works.

Run: pytest visualizer/tests/
"""
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

from idp.tests._browser import chromium_path  # noqa: E402


def _playwright():
    try:
        import playwright.sync_api  # noqa: F401
        return True
    except ImportError:
        return False


pytestmark = [
    pytest.mark.skipif(not _playwright(), reason="playwright is not installed"),
    pytest.mark.skipif(not chromium_path(), reason="no chromium to drive"),
]


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    """The real app, under uvicorn, as an operator."""
    data = tmp_path_factory.mktemp("diagrams")
    port = _free_port()
    env = dict(os.environ,
               SYSIBLE_VISUALIZER_DATA_DIR=str(data),
               SYSIBLE_VISUALIZER_DB_PATH=str(data / "diagrams.db"),
               SYSIBLE_VISUALIZER_LOCAL_ROLE="operator",
               SYSIBLE_VISUALIZER_TRUST_GATEWAY_AUTH="0",
               PYTHONPATH=HERE)
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.app:app",
         "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=HERE, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        if proc.poll() is not None:
            raise AssertionError("uvicorn died:\n"
                                 + proc.stdout.read().decode("utf-8", "replace"))
        try:
            import urllib.request
            urllib.request.urlopen(base + "/api/health", timeout=0.5).read()
            break
        except Exception:
            time.sleep(0.1)
    else:
        proc.kill()
        raise AssertionError("uvicorn never answered")
    yield base, str(data)
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


@pytest.fixture(scope="module")
def page(server):
    from playwright.sync_api import sync_playwright
    base, _ = server
    with sync_playwright() as p:
        b = p.chromium.launch(executable_path=chromium_path(),
                              args=["--no-sandbox", "--disable-dev-shm-usage"])
        ctx = b.new_context(accept_downloads=True, viewport={"width": 1500, "height": 950})
        pg = ctx.new_page()
        errors = []
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.goto(base + "/")
        pg.wait_for_selector("#home-grid .vcard")
        yield pg, errors, base
        b.close()


def _open_diagrams(pg):
    """Idempotent on purpose. The home card stays in the DOM once the diagram
    view is open, just hidden -- so clicking it again waits forever on an
    element that will never be clickable, which is what the first run of this
    file did on every test after the first."""
    if pg.is_visible("#diag"):
        return
    if not pg.is_visible("#home"):
        pg.click("#home-btn")
        pg.wait_for_selector("#home-grid .vcard")
    pg.get_by_text("Architecture diagrams").first.click()
    pg.wait_for_selector("#diag:not([hidden])")


def _make(pg, name):
    pg.once("dialog", lambda d: d.accept(name))
    pg.click("#diag-new")
    pg.wait_for_function(
        "() => document.querySelector('#diag-pick') "
        "&& document.querySelector('#diag-pick').selectedOptions.length "
        "&& document.querySelector('#diag-pick').selectedOptions[0].text === %s"
        % json.dumps(name))


def _shapes(pg):
    return pg.eval_on_selector_all("#diag-svg .dshape", "els => els.map(e => e.dataset.id)")


def _box(pg, shape_id):
    """The shape's box on screen, measured on its <g>.

    Not on a `rect` inside it: a Store is a <path> and a Cloud is a <path>, so
    looking for a rectangle finds nothing for two of the five kinds and this
    helper quietly became a test of which shapes happen to be rectangles.
    """
    return pg.eval_on_selector(f'.dshape[data-id="{shape_id}"]',
                               "e => e.getBoundingClientRect().toJSON()")


# ------------------------------------------------------------------- the view

def test_the_console_offers_diagrams(page):
    pg, errors, _ = page
    _open_diagrams(pg)
    assert not errors, errors
    assert pg.is_visible("#bar-diag")
    assert pg.is_visible("#diag-canvas")


def test_a_diagram_can_be_created(page):
    pg, errors, _ = page
    _open_diagrams(pg)
    _make(pg, "Edge network")
    assert not errors, errors
    assert pg.input_value("#diag-pick")


# ------------------------------------------------------------------- drawing

def test_a_shape_can_be_added(page):
    pg, errors, _ = page
    _open_diagrams(pg)
    before = len(_shapes(pg))
    pg.click("#diag-add-server")
    assert len(_shapes(pg)) == before + 1, "clicking Box added nothing to the canvas"
    assert not errors, errors


def test_the_shape_carries_its_own_colours_not_a_css_class(page):
    """The export depends on this. An SVG loaded into an <img> cannot reach the
    page's stylesheet, so a shape styled by class exports as a blank outline."""
    pg, errors, _ = page
    _open_diagrams(pg)
    fill = pg.eval_on_selector("#diag-svg .dshape rect", "e => e.getAttribute('fill')")
    assert fill and fill.startswith("#"), f"fill is {fill!r}, not an explicit colour"


def test_a_shape_can_be_dragged_to_a_new_place(page):
    pg, errors, _ = page
    _open_diagrams(pg)
    sid = _shapes(pg)[0]
    before = _box(pg, sid)
    pg.mouse.move(before["x"] + before["width"] / 2, before["y"] + before["height"] / 2)
    pg.mouse.down()
    pg.mouse.move(before["x"] + before["width"] / 2 + 160,
                  before["y"] + before["height"] / 2 + 90, steps=12)
    pg.mouse.up()
    after = _box(pg, sid)
    assert abs(after["x"] - before["x"]) > 80, (
        f"the shape did not move: {before['x']} -> {after['x']}")
    assert not errors, errors


def test_two_shapes_can_be_connected(page):
    pg, errors, _ = page
    _open_diagrams(pg)
    # Through the picker, which is how the fifteen kinds without a shortcut
    # button are reached.
    pg.select_option("#diag-kind", "store")
    pg.click("#diag-add")
    ids = _shapes(pg)
    assert len(ids) >= 2

    first = _box(pg, ids[0])
    pg.mouse.click(first["x"] + first["width"] / 2, first["y"] + first["height"] / 2)
    pg.click("#diag-connect")
    second = _box(pg, ids[1])
    pg.mouse.click(second["x"] + second["width"] / 2, second["y"] + second["height"] / 2)

    assert pg.eval_on_selector_all("#diag-svg .dedge", "e => e.length"), (
        "connecting two shapes drew no line")
    assert not errors, errors


def test_a_shape_can_be_relabelled(page):
    pg, errors, _ = page
    _open_diagrams(pg)
    sid = _shapes(pg)[0]
    b = _box(pg, sid)
    pg.mouse.click(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2)
    pg.once("dialog", lambda d: d.accept("Edge firewall"))
    pg.mouse.dblclick(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2)
    text = pg.eval_on_selector(f'.dshape[data-id="{sid}"]', "e => e.textContent")
    assert "Edge firewall" in text, f"the label did not change: {text!r}"
    assert not errors, errors


# ----------------------------------------------------------------- persisting

def test_a_press_that_moves_a_pixel_does_not_rebuild_the_canvas(page):
    """DRAG_SLOP, tested as the invariant rather than through a double-click.

    A real click is never perfectly still. Without the threshold, one pixel of
    hand tremor starts a "drag", the canvas is rebuilt, and the element the
    press landed on is destroyed -- so the browser never completes the click,
    and nothing that depends on one (click, double-click, rename) can ever
    fire. That cost an afternoon here, and it is invisible to
    Playwright's mouse.click, which does not move between press and release.

    So this asserts the thing that actually matters: the node survives. A
    marker is set on it, the pointer presses and twitches, and the marker is
    still there afterwards only if nothing re-rendered.
    """
    pg, errors, _ = page
    _open_diagrams(pg)
    sid = _shapes(pg)[0]
    b = _box(pg, sid)
    cx, cy = b["x"] + b["width"] / 2, b["y"] + b["height"] / 2

    pg.eval_on_selector(f'.dshape[data-id="{sid}"]', "e => { e.__survived = true; }")
    pg.mouse.move(cx, cy)
    pg.mouse.down()
    pg.mouse.move(cx + 1, cy + 1)          # a hand, not a robot
    pg.mouse.up()

    assert pg.eval_on_selector(f'.dshape[data-id="{sid}"]', "e => !!e.__survived"), (
        "a one-pixel twitch rebuilt the canvas; every click on it would be lost")
    assert pg.eval_on_selector_all(
        f'.dshape[data-id="{sid}"] .dhandle', "e => e[0].getAttribute('opacity')") == "1", (
        "the shape was not selected by that click")
    assert not errors, errors


def test_a_real_drag_does_rebuild_it(page):
    """The other half: past the threshold, the canvas must follow the pointer."""
    pg, errors, _ = page
    _open_diagrams(pg)
    sid = _shapes(pg)[0]
    b = _box(pg, sid)
    cx, cy = b["x"] + b["width"] / 2, b["y"] + b["height"] / 2

    pg.eval_on_selector(f'.dshape[data-id="{sid}"]', "e => { e.__survived = true; }")
    pg.mouse.move(cx, cy)
    pg.mouse.down()
    pg.mouse.move(cx + 60, cy + 40, steps=6)
    pg.mouse.up()

    assert not pg.eval_on_selector(f'.dshape[data-id="{sid}"]', "e => !!e.__survived"), (
        "a 60-pixel drag did not redraw anything")


def test_saving_survives_a_reload(page, server):
    pg, errors, base = page
    _, data = server
    _open_diagrams(pg)
    drawn = len(_shapes(pg))
    assert drawn >= 2

    pg.click("#diag-save")
    pg.wait_for_function("() => document.querySelector('#diag-save').textContent === 'Saved'")

    pg.goto(base + "/")
    pg.wait_for_selector("#home-grid .vcard")
    _open_diagrams(pg)
    pg.wait_for_function("() => document.querySelectorAll('#diag-svg .dshape').length > 0")

    assert len(_shapes(pg)) == drawn, "the reloaded diagram lost shapes"
    assert "Edge firewall" in pg.inner_text("#diag-canvas"), (
        "the reloaded diagram lost its labels")
    assert not errors, errors


def test_what_was_saved_is_what_the_server_stored(page, server):
    """Through the API, not the page, so a client that renders from its own
    memory cannot pass this."""
    import urllib.request
    pg, errors, base = page
    raw = urllib.request.urlopen(base + "/api/diagrams").read()
    listing = json.loads(raw)["diagrams"]
    assert listing, "nothing was stored"
    one = json.loads(urllib.request.urlopen(
        base + "/api/diagrams/" + str(listing[0]["id"])).read())["diagram"]
    assert len(one["doc"]["shapes"]) >= 2
    assert any(s.get("label") == "Edge firewall" for s in one["doc"]["shapes"]), (
        "the label reached the screen but not the database")
    assert one["doc"]["edges"], "the connection was not stored"


# ------------------------------------------------------------------ exporting

def test_the_svg_export_is_a_standalone_file(page, tmp_path):
    pg, errors, _ = page
    _open_diagrams(pg)
    with pg.expect_download() as got:
        pg.click("#diag-svg-btn")
    dl = got.value
    out = tmp_path / "export.svg"
    dl.save_as(str(out))
    text = out.read_text(encoding="utf-8")

    assert text.startswith("<svg"), text[:80]
    assert 'xmlns="http://www.w3.org/2000/svg"' in text, "not a standalone SVG document"
    assert "Edge firewall" in text, "the export is missing the labels"
    assert re.search(r'fill="#[0-9a-fA-F]{3,6}"', text), (
        "nothing in the export carries a colour; it would open as black on white")
    assert "<marker" in text, "the arrowheads are defined outside the exported file"
    # Editing furniture must not travel into a file somebody puts in a document.
    assert "dhandle" not in text, "the resize handles are in the exported file"
    assert 'stroke="transparent"' not in text, (
        "the invisible click targets are in the exported file")
    assert not errors, errors


def test_the_svg_export_is_named_after_the_diagram(page, tmp_path):
    pg, errors, _ = page
    _open_diagrams(pg)
    with pg.expect_download() as got:
        pg.click("#diag-svg-btn")
    assert got.value.suggested_filename == "Edge-network.svg", got.value.suggested_filename


def test_the_png_export_produces_a_real_png(page, tmp_path):
    pg, errors, _ = page
    _open_diagrams(pg)
    with pg.expect_download() as got:
        pg.click("#diag-png-btn")
    out = tmp_path / "export.png"
    got.value.save_as(str(out))
    data = out.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n", "that is not a PNG"
    assert len(data) > 2000, f"a {len(data)}-byte PNG is an empty canvas"
    assert not errors, errors


# -------------------------------------------------------------------- theme

def _paint(pg):
    return pg.eval_on_selector("#diag-svg", "e => e.style.background")


def _set_theme(pg, theme):
    """Switch the console theme and wait for the canvas to actually repaint.

    Waits for the EXPECTED paint, not for a change: headless Chromium reports
    prefers-color-scheme light, so the console is already light when this file
    runs and asking for light changed nothing -- a wait for "different" then
    hung for the full timeout on a page that was perfectly correct.
    """
    want = {"light": "rgb(255, 255, 255)", "dark": "rgb(11, 16, 22)"}[theme]
    pg.evaluate("t => document.documentElement.setAttribute('data-theme', t)", theme)
    pg.wait_for_function(
        "w => { const s = document.querySelector('#diag-svg');"
        " return s && s.style.background === w; }", arg=want)
    return want


def test_the_canvas_follows_the_console_theme(page):
    """A black drawing surface inside a light page looks like a bug, and that is
    how this first rendered: the palette was hardcoded dark while the console
    follows <html data-theme>."""
    pg, errors, _ = page
    _open_diagrams(pg)

    _set_theme(pg, "light")
    light = _paint(pg)
    _set_theme(pg, "dark")
    dark = _paint(pg)

    assert light and dark and light != dark, (
        f"the canvas paint did not change with the theme: {light!r} / {dark!r}")
    assert not errors, errors


def test_the_export_uses_the_theme_the_author_drew_in(page, tmp_path):
    """A light-theme export must not be a dark rectangle in somebody's slide."""
    pg, errors, _ = page
    _open_diagrams(pg)
    _set_theme(pg, "light")
    with pg.expect_download() as got:
        pg.click("#diag-svg-btn")
    out = tmp_path / "light.svg"
    got.value.save_as(str(out))
    text = out.read_text(encoding="utf-8")
    assert '#ffffff' in text.lower(), (
        "a light-theme export has no white paper in it:\n" + text[:200])
    assert '#0b1016' not in text.lower(), "the dark paper leaked into a light export"

    _set_theme(pg, "dark")
    with pg.expect_download() as got:
        pg.click("#diag-svg-btn")
    out2 = tmp_path / "dark.svg"
    got.value.save_as(str(out2))
    assert '#0b1016' in out2.read_text(encoding="utf-8").lower()
    assert not errors, errors


# ------------------------------------------- joining things up by dragging

def _port(pg, shape_id, which=1):
    """One of a shape's four connection dots, in screen pixels. Index order is
    the markup's: top, right, bottom, left."""
    return pg.eval_on_selector_all(
        f'.dshape[data-id="{shape_id}"] .dport',
        "els => els.map(e => e.getBoundingClientRect().toJSON())")[which]


def _edges(pg):
    return pg.eval_on_selector_all("#diag-svg .dedge", "e => e.map(x => x.dataset.id)")


def _drag(pg, frm, to):
    a = _port(pg, frm)
    b = _box(pg, to)
    pg.mouse.move(a["x"] + a["width"] / 2, a["y"] + a["height"] / 2)
    pg.mouse.down()
    pg.mouse.move(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2, steps=8)
    pg.mouse.up()


def _shove(pg, shape_id, dx, dy):
    """Drag a shape by its middle. New shapes are dropped in a cascade 18px
    apart, so two of them land on top of each other and the lower one's
    connection points are behind the upper one -- the same as any two
    overlapping shapes anywhere. Pull them apart first, as a person would."""
    b = _box(pg, shape_id)
    pg.mouse.move(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2)
    pg.mouse.down()
    pg.mouse.move(b["x"] + b["width"] / 2 + dx, b["y"] + b["height"] / 2 + dy, steps=8)
    pg.mouse.up()


@pytest.fixture(scope="module")
def two(page):
    """A diagram of its own with exactly two shapes, so the drag tests do not
    depend on what the drawing tests left behind."""
    pg, errors, _ = page
    _open_diagrams(pg)
    pg.once("dialog", lambda d: d.accept("Routes"))
    pg.click("#diag-new")
    pg.wait_for_function(
        "() => document.querySelector('#diag-pick').selectedOptions[0].text === 'Routes'")
    pg.click("#diag-add-server")
    pg.select_option("#diag-kind", "router")
    pg.click("#diag-add")
    ids = _shapes(pg)
    assert len(ids) == 2, ids
    _shove(pg, ids[1], 250, 150)
    assert _box(pg, ids[0])["x"] + _box(pg, ids[0])["width"] < _box(pg, ids[1])["x"], (
        "the two shapes still overlap, so one's connection points are behind the other")
    return pg, errors, ids


def test_a_shape_offers_connection_points(two):
    """The discoverability fix. Connect-then-click existed and worked and
    nobody found it; a dot on the edge of a box is where everyone looks."""
    pg, errors, ids = two
    dots = pg.eval_on_selector_all(f'.dshape[data-id="{ids[0]}"] .dport', "e => e.length")
    assert dots == 4, f"{dots} connection points, expected one per edge"
    assert not errors, errors


def test_dragging_from_one_to_another_draws_a_line(two):
    pg, errors, ids = two
    _drag(pg, ids[0], ids[1])
    assert len(_edges(pg)) == 1, f"the drag drew {len(_edges(pg))} lines"
    assert not errors, errors


def test_dragging_it_back_makes_the_route_two_way(two):
    """Asked for as "routes from icons to others back and forth". Drawing it
    back again is the gesture; an arrow at both ends is the result."""
    pg, errors, ids = two
    _drag(pg, ids[1], ids[0])

    assert len(_edges(pg)) == 1, (
        "dragging back added a second line instead of making the first two-way; "
        "two lines between the same pair sit exactly on top of each other")
    assert pg.eval_on_selector("#diag-svg .dedge .dline",
                               "e => e.getAttribute('marker-start')"), (
        "the line has no arrowhead at the far end")


def test_dragging_it_back_again_takes_the_second_arrow_off(two):
    """The gesture is its own undo, which is the only way to remove it."""
    pg, errors, ids = two
    _drag(pg, ids[1], ids[0])
    assert not pg.eval_on_selector("#diag-svg .dedge .dline",
                                   "e => e.getAttribute('marker-start')")
    assert len(_edges(pg)) == 1


def test_dragging_the_same_way_twice_changes_nothing(two):
    """There is already a line saying exactly that."""
    pg, errors, ids = two
    before = pg.eval_on_selector("#diag-svg .dedge .dline",
                                 "e => e.getAttribute('marker-start')")
    _drag(pg, ids[0], ids[1])
    assert len(_edges(pg)) == 1
    assert pg.eval_on_selector("#diag-svg .dedge .dline",
                               "e => e.getAttribute('marker-start')") == before


# ------------------------------------------------------- more than five kinds

def test_the_picker_offers_every_kind(page):
    pg, errors, _ = page
    _open_diagrams(pg)
    kinds = pg.eval_on_selector_all("#diag-kind option", "e => e.map(o => o.value)")
    for want in ("server", "hypervisor", "vm", "router", "switch", "firewall",
                 "balancer", "storage", "container", "user", "cloud", "store",
                 "zone", "note"):
        assert want in kinds, f"{want} is not offered: {kinds}"


def test_a_kind_with_a_glyph_draws_one(page):
    pg, errors, _ = page
    _open_diagrams(pg)
    pg.select_option("#diag-kind", "router")
    pg.click("#diag-add")
    sid = _shapes(pg)[-1]
    paths = pg.eval_on_selector_all(f'.dshape[data-id="{sid}"] g path', "e => e.length")
    assert paths >= 1, "a router was drawn with no mark to tell it from a box"
    assert not errors, errors


def test_the_export_leaves_out_the_connection_points(page, tmp_path):
    """They exist to be dragged from, not to appear in somebody's document."""
    pg, errors, _ = page
    _open_diagrams(pg)
    with pg.expect_download() as got:
        pg.click("#diag-svg-btn")
    out = tmp_path / "ports.svg"
    got.value.save_as(str(out))
    assert "dport" not in out.read_text(encoding="utf-8")


# ------------------------------------------- one icon per kind, all different

def test_no_two_kinds_are_drawn_with_the_same_mark(page):
    """The complaint was "these should all be different icons". Four boxes in
    a row with near-identical marks is what it looked like, and the router and
    the switch really were the same drawing with the arrows moved."""
    pg, errors, _ = page
    _open_diagrams(pg)
    marks = pg.evaluate(
        "() => Object.fromEntries(Object.entries(SHAPE_KINDS)"
        ".map(([k, v]) => [k, SHAPE_ICONS[v.icon] || '']))")
    seen = {}
    for kind, path in marks.items():
        if not path:
            continue
        assert path not in seen, f"{kind} is drawn exactly like {seen[path]}"
        seen[path] = kind
    assert not errors, errors


def test_every_kind_is_tellable_from_every_other(page):
    """A kind is distinguishable either by its own mark or by an outline that
    is not a rectangle. Nothing may rely on its label alone."""
    pg, errors, _ = page
    _open_diagrams(pg)
    # The four without a mark are the four whose OUTLINE is the icon: the
    # database cylinder, the cloud, the dashed zone and the deliberately plain
    # box. Any other kind losing its mark is a kind nobody can identify.
    bare = pg.evaluate(
        "() => Object.entries(SHAPE_KINDS).filter(([k, v]) => !SHAPE_ICONS[v.icon])"
        ".map(([k]) => k).sort()")
    assert bare == ["box", "cloud", "store", "zone"], bare


def test_the_marks_are_big_enough_to_look_at(page):
    """They were 14 units in the corner of a 70-unit box, which is most of
    where "they all look the same" came from.

    As a FRACTION of the shape, because the canvas is at whatever zoom the
    last test left it at and a screen-pixel figure measures that instead."""
    pg, errors, _ = page
    _open_diagrams(pg)
    pg.select_option("#diag-kind", "firewall")
    pg.click("#diag-add")
    sid = _shapes(pg)[-1]
    # Against the BODY, not the group: the group's box now includes the
    # connection points, which stick out past the shape on every side.
    ratio = pg.eval_on_selector(f'.dshape[data-id="{sid}"]', """e => {
        const mark = e.querySelector('g').getBoundingClientRect().height;
        return mark / e.firstElementChild.getBoundingClientRect().height;
    }""")
    assert ratio >= 0.15, (
        f"the mark is {ratio:.0%} of the shape it is meant to identify; it was "
        "12% when four different kinds all looked the same")


# ------------------------------------------ rearranging a connector once drawn

@pytest.fixture(scope="module")
def wired(page):
    """Three shapes and one connector between the first two, laid out clear of
    each other, in a diagram of its own."""
    pg, errors, _ = page
    _open_diagrams(pg)
    pg.once("dialog", lambda d: d.accept("Routing"))
    pg.click("#diag-new")
    pg.wait_for_function(
        "() => document.querySelector('#diag-pick').selectedOptions[0].text === 'Routing'")
    pg.evaluate("""() => {
      dDoc.shapes = [
        {id: 'one', kind: 'server', label: 'one', x: 120, y: 120, w: 170, h: 74},
        {id: 'two', kind: 'router', label: 'two', x: 620, y: 120, w: 150, h: 70},
        {id: 'three', kind: 'store', label: 'three', x: 620, y: 460, w: 150, h: 86},
      ];
      dDoc.edges = [{id: 'wire', from: 'one', to: 'two', label: ''}];
      dSel = null; dRender(); dFit();
    }""")
    return pg, errors


def _edge(pg, eid="wire"):
    return pg.evaluate("(id) => dDoc.edges.find(e => e.id === id)", eid)


def _grab(pg, sel):
    return pg.eval_on_selector(sel, "e => e.getBoundingClientRect().toJSON()")


def _pick(pg, eid="wire"):
    """Click the connector a QUARTER of the way along, not in the middle: the
    bend handle sits on the middle and takes the click, which is correct
    behaviour and makes a plain `click` on the line time out."""
    at = pg.evaluate("""(id) => {
      const svg = document.querySelector('#diag-svg');
      const path = document.querySelector('.dedge[data-id="' + id + '"] .dline');
      const p = path.getPointAtLength(path.getTotalLength() * 0.25);
      const s = p.matrixTransform(svg.getScreenCTM());
      return {x: s.x, y: s.y};
    }""", eid)
    pg.mouse.click(at["x"], at["y"])


def _screen(pg, x, y):
    """A point in the drawing, in screen pixels. Picking drag targets by
    adding pixels to a handle's position is how you end up dragging something
    off the top of the canvas, where the next pointerdown lands on the
    toolbar and the gesture silently does nothing."""
    return pg.evaluate("""(p) => {
      const svg = document.querySelector('#diag-svg');
      const pt = svg.createSVGPoint(); pt.x = p.x; pt.y = p.y;
      const s = pt.matrixTransform(svg.getScreenCTM());
      return {x: s.x, y: s.y};
    }""", {"x": x, "y": y})


def _pull(pg, sel, to_x, to_y):
    b = _grab(pg, sel)
    pg.mouse.move(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2)
    pg.mouse.down()
    pg.mouse.move(to_x, to_y, steps=10)
    pg.mouse.up()


def test_a_chosen_connector_offers_three_handles(wired):
    """One at each end to move it somewhere else, one in the middle to bend
    it. Asked for as "I should also be able to rearrange the arrows"."""
    pg, errors = wired
    _pick(pg)
    shown = pg.eval_on_selector_all(
        '.dedge[data-id="wire"] .dend, .dedge[data-id="wire"] .dbend',
        "e => e.filter(h => h.getAttribute('opacity') === '1').length")
    assert shown == 3, f"{shown} handles on the chosen connector"
    assert not errors, errors


def test_the_handles_are_hidden_until_it_is_chosen(wired):
    pg, errors = wired
    pg.click("#diag-svg", position={"x": 20, "y": 20})     # empty canvas
    shown = pg.eval_on_selector_all(
        '.dedge[data-id="wire"] .dend, .dedge[data-id="wire"] .dbend',
        "e => e.filter(h => h.getAttribute('opacity') === '1').length")
    assert shown == 0, "the handles are on show on a connector nobody chose"


def test_dragging_the_middle_handle_bends_the_line(wired):
    pg, errors = wired
    _pick(pg)
    mid = pg.evaluate("() => dStraightMid(dDoc.edges.find(e => e.id === 'wire'))")
    to = _screen(pg, mid["x"], mid["y"] + 220)
    _pull(pg, '.dedge[data-id="wire"] .dbend', to["x"], to["y"])
    e = _edge(pg)
    assert e.get("bend"), "nothing was stored, so the bend is gone on reload"
    assert "Q" in pg.eval_on_selector('.dedge[data-id="wire"] .dline',
                                      "e => e.getAttribute('d')"), (
        "the line is still drawn straight through the point it was bent at")
    assert not errors, errors


def test_the_bend_handle_follows_the_line_it_bent(wired):
    """It has to stay ON the curve. Put the control point at the dragged
    point instead and the line lags the pointer by half the distance, so the
    handle ends up beside the line it is supposed to be bending."""
    pg, errors = wired
    pg.evaluate("""() => {
      const e = dDoc.edges.find(x => x.id === 'wire');
      e.bend = {x: 300, y: 330};          // well off the straight line
      dRender(); dSelect('edge', 'wire');
    }""")
    off = pg.evaluate("""() => {
      const dot = document.querySelector('.dedge[data-id="wire"] .dbend');
      const path = document.querySelector('.dedge[data-id="wire"] .dline');
      const cx = +dot.getAttribute('cx'), cy = +dot.getAttribute('cy');
      let best = Infinity;
      const n = path.getTotalLength();
      for (let i = 0; i <= 200; i++) {
        const p = path.getPointAtLength(n * i / 200);
        best = Math.min(best, Math.hypot(p.x - cx, p.y - cy));
      }
      return best;
    }""")
    assert off < 1.5, f"the handle sits {off:.1f} units off the line it bends"
    pg.evaluate("() => { delete dDoc.edges[0].bend; dRender(); dSelect('edge','wire'); }")


def test_a_label_does_not_sit_on_the_bend_handle(wired):
    """Centred on the midpoint the chip covered the handle, so a labelled
    connector could not be bent at all."""
    pg, errors = wired
    pg.evaluate("() => { dDoc.edges[0].label = 'uplink'; dRender(); dSelect('edge','wire'); }")
    chip = _grab(pg, '.dedge[data-id="wire"] rect')
    dot = _grab(pg, '.dedge[data-id="wire"] .dbend')
    gap = abs((chip["y"] + chip["height"] / 2) - (dot["y"] + dot["height"] / 2))
    assert gap > 8, f"the label sits {gap:.0f}px from the handle, on top of it"
    pg.evaluate("() => { dDoc.edges[0].label = ''; dRender(); dSelect('edge','wire'); }")


def test_dragging_the_middle_handle_back_straightens_it(wired):
    """The gesture is its own undo; there is no straighten button to find.

    BENDS IT FIRST. Written without that it dragged a handle that was already
    on the straight line to where it already was, which moves nothing, and
    then asserted there was no bend -- true before the test did anything. It
    passed against a build where a bend could never be removed at all."""
    pg, errors = wired
    _pick(pg)
    mid = pg.evaluate("() => dStraightMid(dDoc.edges.find(e => e.id === 'wire'))")
    out = _screen(pg, mid["x"], mid["y"] + 220)
    _pull(pg, '.dedge[data-id="wire"] .dbend', out["x"], out["y"])
    assert _edge(pg).get("bend"), "the line would not bend, so nothing is proven"
    back = _screen(pg, mid["x"], mid["y"])
    _pull(pg, '.dedge[data-id="wire"] .dbend', back["x"], back["y"])
    assert not _edge(pg).get("bend"), "the bend survived being dragged back"
    assert "Q" not in pg.eval_on_selector('.dedge[data-id="wire"] .dline',
                                          "e => e.getAttribute('d')")


def test_dragging_an_end_moves_it_to_another_shape(wired):
    pg, errors = wired
    _pick(pg)
    target = _box(pg, "three")
    _pull(pg, '.dedge[data-id="wire"] .dend[data-eend="to"]',
          target["x"] + target["width"] / 2, target["y"] + target["height"] / 2)
    assert _edge(pg)["to"] == "three", (
        "the end was dropped on another shape and stayed where it was")
    assert len(_edges(pg)) == 1, "re-attaching drew a second connector"
    assert not errors, errors


def test_dropping_an_end_on_a_connection_point_pins_that_side(wired):
    """Dropped on a dot it stays on that side of the box; dropped on the body
    it goes back to following the other end. Those are the only two states."""
    pg, errors = wired
    _pick(pg)
    port = pg.eval_on_selector_all('.dshape[data-id="three"] .dport',
                                   "e => e.map(x => x.getBoundingClientRect().toJSON())")[0]
    _pull(pg, '.dedge[data-id="wire"] .dend[data-eend="to"]',
          port["x"] + port["width"] / 2, port["y"] + port["height"] / 2)
    assert _edge(pg).get("toSide") == "N", (
        "dropped on the top dot and the connector still floats to wherever")
    # In drawing units, against the shape's own stored box: a screen-pixel
    # comparison measures whatever zoom the canvas happens to be at.
    off = pg.evaluate("""() => {
      const g = dEdgeGeom(dDoc.edges.find(x => x.id === 'wire'));
      const s = dShape('three');
      return {dx: Math.abs(g.p2.x - (s.x + s.w / 2)), dy: Math.abs(g.p2.y - s.y)};
    }""")
    assert off["dx"] < 1 and off["dy"] < 1, (
        f"pinned to the top in the document but drawn {off} away from it")


def test_dropping_it_back_on_the_body_frees_it_again(wired):
    pg, errors = wired
    _pick(pg)
    b = _box(pg, "three")
    _pull(pg, '.dedge[data-id="wire"] .dend[data-eend="to"]',
          b["x"] + b["width"] / 2, b["y"] + b["height"] / 2)
    assert "toSide" not in _edge(pg), "the end stayed pinned to the side it had"


def test_a_bend_is_still_there_after_a_reload(wired):
    pg, errors = wired
    pg.evaluate("""() => {
      const e = dDoc.edges.find(x => x.id === 'wire');
      e.bend = {x: 400, y: 40}; dMark(true); dRender();
    }""")
    pg.click("#diag-save")
    pg.wait_for_function("() => document.querySelector('#diag-save').textContent === 'Saved'")
    pg.reload(wait_until="networkidle")
    _open_diagrams(pg)
    pg.select_option("#diag-pick", label="Routing")
    pg.wait_for_function("() => dDoc.edges.length === 1")
    assert _edge(pg)["bend"] == {"x": 400, "y": 40}, (
        "the bend was not stored, so every reload straightens the drawing out")


def test_the_export_leaves_out_the_connector_handles(wired, tmp_path):
    pg, errors = wired
    _pick(pg)
    with pg.expect_download() as got:
        pg.click("#diag-svg-btn")
    out = tmp_path / "handles.svg"
    got.value.save_as(str(out))
    text = out.read_text(encoding="utf-8")
    for junk in ('class="dend"', 'class="dbend"', 'class="dhit"'):
        assert junk not in text, f"{junk} went into the exported drawing"
