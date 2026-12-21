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
    pg.select_option("#diag-kind", "server")
    pg.click("#diag-add")
    assert len(_shapes(pg)) == before + 1, "clicking Box added nothing to the canvas"
    assert not errors, errors


def test_the_shape_carries_its_own_colours_not_a_css_class(page):
    """The export depends on this. An SVG loaded into an <img> cannot reach the
    page's stylesheet, so a shape styled by class exports as a blank outline."""
    pg, errors, _ = page
    _open_diagrams(pg)
    # On `.dbody` and the label, not on "the first rect in the group": that is
    # now the invisible rectangle that makes a thin icon clickable, and
    # `transparent` is exactly what it is supposed to say.
    seen, bad = pg.eval_on_selector_all(
        "#diag-svg .dshape .dbody, #diag-svg .dshape text", """els => [
            els.length,
            els.flatMap(e => [e.getAttribute('fill'), e.getAttribute('stroke')])
              .filter(v => v !== null && v !== 'none' && !v.startsWith('#'))]""")
    assert seen, "nothing was drawn, so nothing is proven"
    assert bad == [], f"coloured by something other than an explicit value: {bad}"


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
    # Asked of the palette rather than written down here: these were the two
    # paper colours spelled out as rgb() literals, and they rotted the moment
    # the canvas was repainted in the Sysible brand colours. What the test is
    # for is that the canvas FOLLOWS the theme, not what the shade is.
    want = pg.evaluate("""(t) => {
      const hex = (t === 'light' ? DINK_LIGHT : DINK_DARK).paper;
      const n = parseInt(hex.slice(1), 16);
      return 'rgb(' + (n >> 16 & 255) + ', ' + (n >> 8 & 255) + ', ' + (n & 255) + ')';
    }""", theme)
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


# ---- the download buttons --------------------------------------------------
#
# REPORTED: "i should be able to export the architectural diagrams to pdf. I
# don't know what the svg and png buttons do". Both halves were this code's
# fault -- there was no PDF at all, and the other two were bare file
# extensions whose only explanation was a title attribute, which does not
# exist on the touchscreen the report came from.

def test_the_download_group_says_what_it_is_without_hovering(page):
    """A tooltip is not an explanation on a phone. The word has to be on the
    screen."""
    pg, errors, _ = page
    _open_diagrams(pg)
    # THE LABEL IN THE EXPORT GROUP, not the first one on the bar. This matched
    # `.bar .seg-label` and so measured whichever came first in the DOM — which
    # became the diagram picker's "Open" the moment that got a visible word of
    # its own, failing a test about the downloads over a change that was not
    # about them.
    label = pg.eval_on_selector(
        "#diag-svg-btn",
        "b => b.closest('.seg').querySelector('.seg-label').textContent")
    assert label.strip().lower() == "download", \
        "the download buttons are still three bare file extensions"
    for b in ("#diag-svg-btn", "#diag-png-btn", "#diag-pdf-btn"):
        assert pg.is_visible(b), f"{b} is not on the bar"
    assert not errors, errors


def test_a_diagram_downloads_as_a_pdf_poppler_can_open(page, tmp_path):
    """Verified by an INDEPENDENT reader. This PDF is written out by hand --
    sixty lines rather than a library in a console that ships on an ISO -- and
    a hand-written one with a wrong xref offset opens in some readers and not
    others. Asserting on my own bytes would only prove I wrote what I meant to
    write, so poppler is asked to open it instead."""
    import shutil
    import subprocess
    if not shutil.which("pdfinfo"):
        pytest.skip("poppler's pdfinfo is not installed to verify with")
    pg, errors, _ = page
    _open_diagrams(pg)
    _make(pg, "Exportable")
    pg.evaluate("""() => {
      dDoc.shapes = [{id: 'a', kind: 'server', label: 'one', x: 80, y: 80,
                      w: 170, h: 74},
                     {id: 'b', kind: 'router', label: 'two', x: 420, y: 220,
                      w: 150, h: 70}];
      dDoc.edges = [{id: 'e', from: 'a', to: 'b', label: 'uplink'}];
      dSel = null; dRender(); dFit();
    }""")
    with pg.expect_download() as got:
        pg.click("#diag-pdf-btn")
    out = tmp_path / "diagram.pdf"
    got.value.save_as(str(out))

    raw = out.read_bytes()
    assert raw.startswith(b"%PDF-"), f"not a PDF at all: {raw[:40]!r}"
    r = subprocess.run(["pdfinfo", str(out)], capture_output=True, text=True,
                       timeout=30)
    assert r.returncode == 0, f"poppler could not read it:\n{r.stderr}"
    pages = re.search(r"^Pages:\s+(\d+)", r.stdout, re.M)
    assert pages and pages.group(1) == "1", f"expected one page:\n{r.stdout}"
    # The page is the DRAWING's size, so nothing is cropped and nothing is
    # scaled to a paper size nobody asked for.
    size = [l for l in r.stdout.splitlines() if l.startswith("Page size:")]
    assert size, f"poppler reported no page size:\n{r.stdout}"
    w, h = pg.evaluate("() => { const b = dBounds(28); "
                       "return [Math.round(b.w), Math.round(b.h)]; }")
    assert f"{w} x {h}" in size[0], \
        f"the page is {size[0]!r}, not the drawing's {w} x {h}"
    assert not errors, errors


def test_the_pdf_actually_carries_the_drawing(page, tmp_path):
    """A valid empty PDF is still a valid PDF. The image stream has to be in
    there, and it has to be big enough to be the picture rather than a
    placeholder."""
    pg, errors, _ = page
    _open_diagrams(pg)
    with pg.expect_download() as got:
        pg.click("#diag-pdf-btn")
    out = tmp_path / "carries.pdf"
    got.value.save_as(str(out))
    raw = out.read_bytes()
    assert b"/Subtype/Image" in raw, "there is no image in the PDF"
    assert b"/FlateDecode" in raw, "the image stream is not compressed"
    assert b"%%EOF" in raw[-32:], "the file does not end properly"
    assert len(raw) > 2000, f"the PDF is only {len(raw)} bytes — too small to be a drawing"
    assert not errors, errors


def test_every_xref_offset_points_at_the_object_it_claims(page, tmp_path):
    """Poppler FORGIVES a wrong xref -- it rebuilds the table and opens the
    file anyway, which is why the reader test above still passed when every
    offset was deliberately put 7 bytes out. Stricter readers do not, so the
    one thing a hand-written PDF is most likely to get wrong needs a check
    that does not forgive it either."""
    pg, errors, _ = page
    _open_diagrams(pg)
    with pg.expect_download() as got:
        pg.click("#diag-pdf-btn")
    out = tmp_path / "xref.pdf"
    got.value.save_as(str(out))
    raw = out.read_bytes()

    tail = raw[raw.rindex(b"startxref"):]
    start = int(tail.split(b"\n")[1].strip())
    assert raw[start:start + 4] == b"xref", \
        f"startxref points at {raw[start:start + 12]!r}, not the table"
    rows = raw[start:].split(b"\n")
    count = int(rows[1].split()[1])
    for n in range(1, count):
        off = int(rows[2 + n].split()[0])
        want = b"%d 0 obj" % n
        assert raw[off:off + len(want)] == want, (
            f"xref entry {n} points at {raw[off:off + 20]!r}, not {want!r}")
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
    text = out.read_text(encoding="utf-8").lower()
    # From the palette, not written down here. Spelled out as #ffffff and
    # #0b1016, this failed the moment the canvas was repainted in the Sysible
    # brand colours -- while the thing it is for, that an export carries the
    # theme it was drawn in, was still perfectly true.
    paper = pg.evaluate("() => ({light: DINK_LIGHT.paper.toLowerCase(),"
                        " dark: DINK_DARK.paper.toLowerCase()})")
    assert paper["light"] in text, (
        f"a light-theme export has no {paper['light']} paper in it:\n" + text[:200])
    assert paper["dark"] not in text, "the dark paper leaked into a light export"

    _set_theme(pg, "dark")
    with pg.expect_download() as got:
        pg.click("#diag-svg-btn")
    out2 = tmp_path / "dark.svg"
    got.value.save_as(str(out2))
    dark = out2.read_text(encoding="utf-8").lower()
    assert paper["dark"] in dark, f"a dark-theme export has no {paper['dark']} paper"
    assert paper["light"] not in dark, "the light paper leaked into a dark export"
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
    pg.select_option("#diag-kind", "server")
    pg.click("#diag-add")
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
    for want in ("server", "workstation", "hypervisor", "vm", "router", "switch",
                 "firewall", "balancer", "storage", "container", "user", "cloud",
                 "store", "zone", "note"):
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
    """Every kind draws something of its own. Since the icon became the shape
    this is not a nicety: a kind with no drawing renders as an empty patch of
    canvas with a word under it."""
    pg, errors, _ = page
    _open_diagrams(pg)
    glyphs = pg.evaluate(
        "() => Object.fromEntries(Object.entries(SHAPE_KINDS)"
        ".map(([k, v]) => [k, SHAPE_ICONS[v.icon] || '']))")
    framed = {"box", "note", "zone"}      # an outline is what these ARE
    silhouette = {"cloud", "store"}       # drawn as their own shape, at icon size
    for kind, glyph in sorted(glyphs.items()):
        if kind in framed or kind in silhouette:
            assert not glyph, (
                f"{kind} is a shape in its own right and should not also carry "
                "a mark -- a page glyph drawn inside a page")
        else:
            assert glyph, f"{kind} would be drawn as nothing at all"


def test_the_mark_is_the_shape_not_a_badge_on_it(page):
    """It was 14 units in the corner of a 70-unit box, and four kinds in a row
    read as four of the same thing -- "it should just be the glyph not a box
    around it". The drawing of the kind IS the shape now.

    As a FRACTION of the shape, because the canvas is at whatever zoom the
    last test left it at and a screen-pixel figure measures that instead.

    MEASURED ACROSS, AND DOWN AGAINST ITS OWN ALLOWANCE. This used to take the
    mark's height over the box's height with a floor of 0.4, and that stopped
    being the right question when dArtRect began reserving two lines of name
    whether the name uses them or not: the caption and those two lines are a
    third of the box by design, so an icon drawn as large as the layout permits
    cannot reach 40% of the box's HEIGHT however big the drawing is. It still
    reaches 40% of the box's width -- a badge in the corner was 12% -- and it
    still fills its own allowance, which is the regression the height figure
    was really there to catch: a glyph shrinking inside the space it was
    given."""
    pg, errors, _ = page
    _open_diagrams(pg)
    pg.select_option("#diag-kind", "firewall")
    pg.click("#diag-add")
    sid = _shapes(pg)[-1]
    # Against the BODY, not the group: the group's box now includes the
    # connection points, which stick out past the shape on every side.
    m = pg.eval_on_selector(f'.dshape[data-id="{sid}"]', """e => {
        const mark = e.querySelector('.dbody').getBoundingClientRect();
        const box = e.querySelector('.dhitbox').getBoundingClientRect();
        return {mw: mark.width, mh: mark.height, bw: box.width, bh: box.height};
    }""")
    across = m["mw"] / m["bw"]
    assert across >= 0.4, (
        f"the mark is {across:.0%} of the width of the shape it is meant to "
        "identify; it was 12% when it was a badge in the corner and four kinds "
        "all looked alike")
    art = pg.evaluate("id => dArtRect(dShape(id)).h", sid)
    scale = m["bh"] / pg.evaluate("id => dShape(id).h", sid)
    filled = m["mh"] / (art * scale)
    assert filled >= 0.5, (
        f"the drawing fills {filled:.0%} of the {art:.0f} units the layout gave "
        "it, so it is shrinking inside its own space")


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


def _lane(pg):
    """Where the lane sits, and which way it slides.

    A route out of the side of a shape runs its lane VERTICALLY and a route
    out of the top or bottom runs it horizontally, so a drag on the other axis
    is a drag that correctly does nothing. Written without this, these tests
    pushed a side-by-side pair's handle downwards and then complained that the
    line had not moved."""
    return pg.evaluate("""() => {
      const e = dDoc.edges.find(x => x.id === 'wire');
      const g = dEdgeGeom(e);
      return {x: g.mid.x, y: g.mid.y, upright: g.upright};
    }""")


def test_dragging_the_middle_handle_bends_the_line(wired):
    pg, errors = wired
    _pick(pg)
    lane = _lane(pg)
    mid = pg.evaluate("() => dStraightMid(dDoc.edges.find(e => e.id === 'wire'))")
    want = (mid["x"], mid["y"] + 220) if lane["upright"] else (mid["x"] + 200, mid["y"])
    to = _screen(pg, want[0], want[1])
    _pull(pg, '.dedge[data-id="wire"] .dbend', to["x"], to["y"])
    e = _edge(pg)
    assert e.get("bend"), "nothing was stored, so the bend is gone on reload"
    # NOT "is there a Q in the path": every route has rounded corners now, so
    # that is true of a route nobody has touched. Ask whether the LANE moved.
    # On the ROUTE, not on `mid`: mid is the point half way ALONG the path, and
    # once the lane moves the two legs are different lengths, so it sits
    # somewhere on the longer one rather than on the lane. Asserting on mid
    # measured the wrong thing and read as "the lane did not move".
    target = want[1] if lane["upright"] else want[0]
    on_route = pg.evaluate("""(w) => {
      const g = dEdgeGeom(dDoc.edges.find(x => x.id === 'wire'));
      return g.pts.some(p => Math.abs((g.upright ? p.y : p.x) - w) < 12);
    }""", target)
    assert on_route, "no part of the route is where the handle was dragged to"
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
    chip = _grab(pg, '.dedge[data-id="wire"] .dnote')
    dot = _grab(pg, '.dedge[data-id="wire"] .dbend')
    gap = abs((chip["y"] + chip["height"] / 2) - (dot["y"] + dot["height"] / 2))
    assert gap > 8, f"the label sits {gap:.0f}px from the handle, on top of it"
    pg.evaluate("() => { dDoc.edges[0].label = ''; dRender(); dSelect('edge','wire'); }")


# ---- a connection carries a NOTE, not a one-line name ----------------------
#
# It used to be prompt(), which holds one line, so the only thing that could be
# said about a link was its name. What an operator wants to write down about a
# connection -- what it carries, which bridge it crosses, when it was cut over
# -- is three lines, and there was nowhere to put it but a free-floating note
# shape that belongs to nothing and does not move when the drawing does.

def _notelines(pg, eid="wire"):
    """The note exactly as the canvas draws it: one string per tspan."""
    return pg.evaluate("""(id) => Array.from(document.querySelectorAll(
        '.dedge[data-id="' + id + '"] .dnotetext tspan')).map(t => t.textContent)""", eid)


def _clearnote(pg):
    pg.evaluate("() => { dDoc.edges[0].label = ''; dSelect(null); dRender(); }")


# ---- Save must never sit there doing nothing -------------------------------
#
# REPORTED: "the save function doesn't seem to be working". No error, no
# message, nothing -- the button read "Save *" and pressing it changed nothing
# at all. With no diagram open every drawing tool is still live, so a whole
# estate can be laid out on a canvas that was never going to be storable, and
# `if (!dCur) return` threw the press away in silence.

def _nothing_open(pg):
    """The state before a diagram is picked, reached the way the app reaches
    it: dOpen(null) is what runs when the picker has no selection.

    Returns a snapshot for _restore. The `wired` fixture below is module-scoped
    and keeps its scene in memory rather than in the store, so a test that
    empties the canvas leaves every test after it drawing on a blank page --
    the coupling these tests exist to be free of, not to add."""
    snap = pg.evaluate("() => JSON.stringify({cur: dCur, doc: dDoc})")
    pg.evaluate("async () => { await dOpen(null); }")
    pg.wait_for_function("() => dCur === null && dDoc.shapes.length === 0")
    return snap


def _restore(pg, snap):
    pg.evaluate("""(s) => {
      const o = JSON.parse(s);
      dCur = o.cur; dDoc = o.doc; dSel = null; dMark(false); dRender();
    }""", snap)


def test_pressing_save_with_nothing_open_stores_the_drawing(page):
    """The reported bug. Draw, press Save, and the work is in the store -- not
    thrown away, and not left on a canvas with no way off it."""
    pg, errors, _ = page
    _open_diagrams(pg)
    snap = _nothing_open(pg)
    try:
        pg.click("#diag-add")
        pg.wait_for_function("() => dDoc.shapes.length === 1")
        assert pg.eval_on_selector("#diag-save", "b => b.disabled") is False
        pg.once("dialog", lambda d: d.accept("Rescued drawing"))
        pg.click("#diag-save")
        pg.wait_for_function("() => dCur && dCur.name === 'Rescued drawing'",
                             timeout=8000)
        # Off this page and back, so it is the STORE answering, not the canvas.
        shapes = pg.evaluate("""async () => {
          const id = dCur.id;
          await dOpen(null);
          await dOpen(id);
          return dDoc.shapes.length;
        }""")
        assert shapes == 1, "the drawing was not stored"
        assert not errors, errors
    finally:
        _restore(pg, snap)


def test_save_says_something_even_when_there_is_nothing_to_save(page):
    """The rule the bug broke: this button never does nothing. An empty canvas
    with nothing open must not quietly create an empty diagram either."""
    pg, errors, _ = page
    _open_diagrams(pg)
    snap = _nothing_open(pg)
    try:
        # THE STATE ON ARRIVAL, reached the app's way. Whether Save is clickable
        # is decided in two places that disagree: dMark() goes by whether the
        # drawing is dirty, and the bar sync inside dLoadList() goes by write
        # permission alone. So it is live the moment the view opens, over an
        # empty canvas with nothing selected -- which is exactly the press this
        # test is about, and is not reachable by leaving dMark(false) standing.
        pg.evaluate("async () => { await dLoadList(); }")
        pg.wait_for_function("() => !document.querySelector('#diag-save').disabled")
        before = pg.evaluate("() => dList.length")
        # Clear the strip first. dNote replaces its contents, so a message left
        # by an earlier test satisfies "a message appeared" the instant we look
        # and this reads THAT one -- green when run alone, wrong in the file.
        pg.evaluate("() => { const m = document.querySelector('#msgs');"
                    " if (m) m.innerHTML = ''; }")
        pg.click("#diag-save")
        pg.wait_for_function(
            "() => document.querySelectorAll('#msgs .msg').length > 0", timeout=5000)
        said = pg.evaluate("() => document.querySelector('#msgs .msg').textContent")
        assert "nothing on the canvas" in said, said
        assert pg.evaluate("() => dList.length") == before, (
            "it made an empty diagram instead of saying there was nothing to save")
        assert not errors, errors
    finally:
        _restore(pg, snap)


def test_declining_to_name_it_keeps_the_drawing_on_the_canvas(page):
    """Dismissing the name prompt is a change of mind, not a reason to lose an
    afternoon's work."""
    pg, errors, _ = page
    _open_diagrams(pg)
    snap = _nothing_open(pg)
    try:
        pg.click("#diag-add")
        pg.wait_for_function("() => dDoc.shapes.length === 1")
        before = pg.evaluate("() => dList.length")
        pg.once("dialog", lambda d: d.dismiss())
        pg.click("#diag-save")
        pg.wait_for_timeout(500)
        assert pg.evaluate("() => dDoc.shapes.length") == 1, "the drawing was lost"
        assert pg.evaluate("() => document.querySelectorAll('.dshape').length") == 1
        assert pg.evaluate("() => dList.length") == before, "it saved anyway"
        assert not errors, errors
    finally:
        _restore(pg, snap)


def test_a_note_keeps_every_line_the_operator_typed(wired):
    """Three facts about a link are three lines, and all three are on the
    canvas. Collapsing them to one is what the old prompt() did."""
    pg, errors = wired
    pg.evaluate("(n) => { dDoc.edges[0].label = n; dRender(); }",
                "bridged via br0\nVLAN 40\nmigrated 2026-11-14")
    assert _notelines(pg) == ["bridged via br0", "VLAN 40", "migrated 2026-11-14"]
    assert not errors, errors
    _clearnote(pg)


def test_a_run_on_line_is_folded_and_not_stretched_across_the_drawing(wired):
    """One long sentence must not set the width of the block. Folded on word
    boundaries -- which is wrapping, not truncating: every word typed is still
    on the canvas, in order."""
    pg, errors = wired
    long = ("this connection carries replication traffic between the two racks "
            "and is the one that matters")
    pg.evaluate("(n) => { dDoc.edges[0].label = n; dRender(); }", long)
    got = _notelines(pg)
    assert len(got) > 3, f"it was not folded at all: {got}"
    assert all(len(l) <= 26 for l in got), f"a line ran past the fold: {got}"
    assert " ".join(got) == long, f"folding lost or reordered words: {got}"
    w = float(pg.eval_on_selector('.dedge[data-id="wire"] .dnote',
                                  'e => e.getAttribute("width")'))
    assert w < 200, f"the block is {w:.0f} units wide — it was not folded"
    assert not errors, errors
    _clearnote(pg)


def test_a_tall_note_still_clears_the_bend_handle(wired):
    """The one-line chip was pushed off the midpoint by a fixed 15px because it
    covered the handle. A six-line note is six times the problem, so the
    clearance has to grow with the block instead."""
    pg, errors = wired
    pg.evaluate("() => { dDoc.edges[0].label = 'one\\ntwo\\nthree\\nfour\\nfive\\nsix';"
                " dRender(); dSelect('edge','wire'); }")
    assert len(_notelines(pg)) == 6
    box = _grab(pg, '.dedge[data-id="wire"] .dnote')
    dot = _grab(pg, '.dedge[data-id="wire"] .dbend')
    assert box["y"] + box["height"] < dot["y"], (
        "the six-line note reaches down over the bend handle")
    assert not errors, errors
    _clearnote(pg)


def test_a_note_on_a_vertical_lane_moves_aside_not_along_it(wired):
    """CAUGHT BY LOOKING, not by this suite -- every connector in it is a
    straight horizontal one, and the first version of this took its
    perpendicular from the two ENDPOINTS. These routes are orthogonal, so a
    connector between two shapes side by side still spends its middle on a
    vertical trunk; "this edge is horizontal, push the note up" then pushed it
    straight ALONG that trunk, and the line ran through the note and struck the
    text through."""
    pg, errors = wired
    # 'one' (120,120) to 'three' (620,460). Further apart across than down, so
    # the route leaves east and arrives west -- and spends its middle on an
    # UPRIGHT trunk. The two disagree, which is the whole point: a case where
    # they agree cannot tell the two rules apart.
    pg.evaluate("""() => {
      dDoc.edges.push({id: 'diag', from: 'one', to: 'three', label: 'iSCSI'});
      dSel = null; dRender();
    }""")
    seg = pg.evaluate("""() => {
      const svg = document.querySelector('#diag-svg');
      const g = dEdgeGeom(dDoc.edges.find(e => e.id === 'diag'));
      const p = svg.createSVGPoint(); p.x = g.mid.x; p.y = g.mid.y;
      const s = p.matrixTransform(svg.getScreenCTM());
      return {x: s.x, y: s.y,
              endpoints_upright: Math.abs(g.p2.y - g.p1.y) > Math.abs(g.p2.x - g.p1.x),
              lane_upright: Math.abs(g.pts[1].y - g.pts[2].y)
                              > Math.abs(g.pts[1].x - g.pts[2].x)};
    }""")
    assert seg["lane_upright"] and not seg["endpoints_upright"], (
        f"this pair does not exercise the discrepancy: {seg}")
    box = _grab(pg, '.dedge[data-id="diag"] .dnote')
    assert box["x"] > seg["x"] + 2, (
        "the note sits on the upright lane rather than beside it")
    assert box["y"] < seg["y"] < box["y"] + box["height"], (
        "the note was pushed along the lane instead of across it")
    assert not errors, errors
    pg.evaluate("() => { dDoc.edges = dDoc.edges.filter(e => e.id !== 'diag');"
                " dSelect(null); dRender(); }")


def test_clicking_the_note_selects_the_connection_it_names(wired):
    """The block sits clear of the line, well outside the fat invisible hit
    path, so if it did not take the click itself then clicking the thing that
    names a connection would select nothing at all."""
    pg, errors = wired
    pg.evaluate("() => { dDoc.edges[0].label = 'uplink'; dSelect(null); dRender(); }")
    box = _grab(pg, '.dedge[data-id="wire"] .dnote')
    pg.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    assert pg.evaluate("() => dSel && dSel.kind + ':' + dSel.id") == "edge:wire"
    # THE PANEL ITSELF, not only its glyphs. Clicking the middle of the block
    # lands on the text, which is inside the same group, so that click alone
    # still passes with the panel set pointer-events:none -- and every click in
    # the padding, which is most of a short note, would then fall through to
    # the canvas and DESELECT. Mutation testing said so.
    hit = pg.evaluate("""() => {
      const r = document.querySelector('.dedge[data-id="wire"] .dnote')
                        .getBoundingClientRect();
      const el = document.elementFromPoint(r.x + r.width / 2, r.y + 2);
      return el && el.getAttribute('class');
    }""")
    assert hit == "dnote", f"the panel does not take the pointer, {hit!r} does"
    assert not errors, errors
    _clearnote(pg)


def test_the_note_button_is_dead_until_a_connection_is_picked(wired):
    """It writes on a connection, so with a shape selected -- or nothing --
    there is nothing for it to write on. Every other control on that bar turns
    on whenever the diagram can be written to at all; this one cannot."""
    pg, errors = wired
    pg.evaluate("() => { dSelect(null); }")
    assert pg.eval_on_selector("#diag-note-btn", "b => b.disabled") is True
    pg.evaluate("() => { dSelect('shape','one'); }")
    assert pg.eval_on_selector("#diag-note-btn", "b => b.disabled") is True
    _pick(pg)
    assert pg.eval_on_selector("#diag-note-btn", "b => b.disabled") is False
    assert not errors, errors
    _clearnote(pg)


def test_the_editor_opens_on_the_canvas_and_saves_what_was_typed(wired):
    """Through the button and the real textarea, not by assigning to .label:
    the editor is the half of this that can be wired to nothing and still load
    perfectly."""
    pg, errors = wired
    _pick(pg)
    pg.click("#diag-note-btn")
    pg.wait_for_selector("#diag-note-edit")
    pg.fill("#diag-note-edit", "bridged via br0\nVLAN 40")
    pg.keyboard.press("Control+Enter")
    pg.wait_for_function("() => !document.querySelector('#diag-note-edit')")
    assert _edge(pg)["label"] == "bridged via br0\nVLAN 40"
    assert _notelines(pg) == ["bridged via br0", "VLAN 40"]
    # The document is dirty, so the note is something Save will actually store
    # rather than a drawing that disappears on reload.
    assert pg.eval_on_selector("#diag-save", "b => b.textContent") == "Save *"
    assert not errors, errors
    _clearnote(pg)


def test_escape_drops_the_edit_and_leaves_the_note_alone(wired):
    """Esc is the way out that changes nothing. Without it the only way to
    abandon a note half-typed is to retype the old one from memory."""
    pg, errors = wired
    pg.evaluate("() => { dDoc.edges[0].label = 'keep me'; dRender(); }")
    _pick(pg)
    pg.click("#diag-note-btn")
    pg.wait_for_selector("#diag-note-edit")
    pg.fill("#diag-note-edit", "thrown away")
    pg.keyboard.press("Escape")
    pg.wait_for_function("() => !document.querySelector('#diag-note-edit')")
    assert _edge(pg)["label"] == "keep me"
    assert _notelines(pg) == ["keep me"]
    assert not errors, errors
    _clearnote(pg)


def test_a_note_reaches_the_exported_svg(wired):
    """It is drawing content, not editing furniture. The handles and the fat
    invisible hit lines are stripped from an export; the note must not be."""
    pg, errors = wired
    pg.evaluate("() => { dDoc.edges[0].label = 'VLAN 40\\nmigrated'; dRender(); }")
    out = pg.evaluate("() => dSvgMarkup(true)")
    assert "VLAN 40" in out and "migrated" in out, "the export lost the note"
    assert 'class="dbend"' not in out, "the export kept the editing furniture"
    assert not errors, errors
    _clearnote(pg)


def test_dragging_the_middle_handle_back_straightens_it(wired):
    """The gesture is its own undo; there is no straighten button to find.

    BENDS IT FIRST. Written without that it dragged a handle that was already
    on the straight line to where it already was, which moves nothing, and
    then asserted there was no bend -- true before the test did anything. It
    passed against a build where a bend could never be removed at all."""
    pg, errors = wired
    _pick(pg)
    lane = _lane(pg)
    mid = pg.evaluate("() => dStraightMid(dDoc.edges.find(e => e.id === 'wire'))")
    want = (mid["x"], mid["y"] + 220) if lane["upright"] else (mid["x"] + 200, mid["y"])
    out = _screen(pg, want[0], want[1])
    _pull(pg, '.dedge[data-id="wire"] .dbend', out["x"], out["y"])
    assert _edge(pg).get("bend"), "the line would not move, so nothing is proven"
    # The handle has to have somewhere to travel FROM, or the drag back is
    # shorter than DRAG_SLOP, moves nothing, and the test passes on a bend
    # that was never touched.
    back = _screen(pg, mid["x"], mid["y"])
    here = _grab(pg, '.dedge[data-id="wire"] .dbend')
    gap = abs(here["x"] + here["width"] / 2 - back["x"]) + \
          abs(here["y"] + here["height"] / 2 - back["y"])
    assert gap > 20, (
        f"the handle is already {gap:.0f}px from where it would be dragged, so "
        "dragging it there proves nothing")
    _pull(pg, '.dedge[data-id="wire"] .dbend', back["x"], back["y"])
    assert not _edge(pg).get("bend"), "the bend survived being dragged back"
    back = pg.evaluate("""() => {
      const e = dDoc.edges.find(x => x.id === 'wire');
      const g = dEdgeGeom(e), s = dStraightMid(e);
      return Math.hypot(g.mid.x - s.x, g.mid.y - s.y);
    }""")
    assert back < 1, f"the lane is still {back:.0f} units off where it belongs"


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
    # The TOP of the box, not of the drawing: the kind is written across the
    # top of the box and the name across the bottom, so a line that meets the
    # drawing there would run through the words. The sides are the other way
    # round, and dSideAnchor says why.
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


# ------------------------------------------------- the icon IS the shape now

def _add(pg, kind):
    """The id of what was just added, from the selection rather than from the
    end of the DOM: zones paint FIRST so that a shape dropped on one stays
    clickable, so a new zone is not the last element on the canvas."""
    pg.select_option("#diag-kind", kind)
    pg.click("#diag-add")
    sid = pg.evaluate("() => dSel && dSel.id")
    assert sid, "nothing was added"
    return sid


def test_an_icon_kind_has_no_box_drawn_round_it(page):
    """Reported as "It should just be the glyph not a box around it"."""
    pg, errors, _ = page
    _open_diagrams(pg)
    sid = _add(pg, "router")
    # Furniture excluded: the resize handle is a filled rectangle too, and it
    # is not a box round the shape -- it is the corner you drag.
    painted = pg.eval_on_selector_all(
        f'.dshape[data-id="{sid}"] rect',
        """els => els.filter(e => !e.classList.contains('dhandle')
                                 && (e.getAttribute('fill') || '').startsWith('#')
           ).length""")
    assert painted == 0, f"{painted} filled rectangles are still drawn round the icon"
    assert pg.eval_on_selector(f'.dshape[data-id="{sid}"] .dbody',
                               "e => e.tagName.toLowerCase()") == "g", (
        "the body of an icon kind should be the drawing itself")
    assert not errors, errors


def test_the_name_sits_under_the_icon(page):
    pg, errors, _ = page
    _open_diagrams(pg)
    sid = _add(pg, "firewall")
    # A shape arrives unnamed -- the kind above it is the only text until
    # somebody types one, so without this the "name" measured here IS the
    # caption and the test passes on the wrong element.
    pg.evaluate("id => { dShape(id).label = 'edge-fw'; dRender(); }", sid)
    # The FIRST text is the kind, above the icon; the name is the last one.
    # Reading `querySelector('text')` now measures the caption and passes while
    # the name sits anywhere at all.
    where = pg.eval_on_selector(f'.dshape[data-id="{sid}"]', """e => {
        const art = e.querySelector('.dbody').getBoundingClientRect();
        const t = [...e.querySelectorAll('text')];
        return {artTop: art.top, artBottom: art.bottom,
                kindBottom: t[0].getBoundingClientRect().bottom,
                nameTop: t[t.length - 1].getBoundingClientRect().top,
                kind: t[0].textContent, name: t[t.length - 1].textContent};
    }""")
    assert where["nameTop"] >= where["artBottom"] - 1, (
        f"the name is drawn over the icon, not under it: {where}")
    assert where["kindBottom"] <= where["artTop"] + 1, (
        f"the kind is not above the icon: {where}")
    assert where["kind"] == "FIREWALL" and where["name"] == "edge-fw", where


def test_a_zone_and_a_note_keep_their_outline(page):
    """They are not things with a picture; an outline is what they ARE -- a
    container to drop shapes into, and a sticky with words on it."""
    pg, errors, _ = page
    _open_diagrams(pg)
    for kind in ("zone", "note"):
        sid = _add(pg, kind)
        tag = pg.eval_on_selector(f'.dshape[data-id="{sid}"] .dbody',
                                  "e => e.tagName.toLowerCase()")
        fill = pg.eval_on_selector(f'.dshape[data-id="{sid}"] .dbody',
                                   "e => e.getAttribute('fill')")
        assert tag == "rect" and fill.startswith("#"), f"{kind}: {tag} {fill}"
        assert pg.eval_on_selector_all(f'.dshape[data-id="{sid}"] .dbody path',
                                       "e => e.length") == 0, (
            f"a {kind} is drawing a mark inside itself")


def test_a_chosen_shape_is_ringed(page):
    """With no box to thicken, an icon-only shape had nothing to show for
    being chosen."""
    pg, errors, _ = page
    _open_diagrams(pg)
    sid = _add(pg, "server")
    on = pg.eval_on_selector(f'.dshape[data-id="{sid}"] .dselbox',
                             "e => e.getAttribute('opacity')")
    assert on == "1", "the shape was just added and chosen, and shows no ring"
    pg.click("#diag-svg", position={"x": 15, "y": 15})
    off = pg.eval_on_selector(f'.dshape[data-id="{sid}"] .dselbox',
                              "e => e.getAttribute('opacity')")
    assert off == "0", "the ring stays on a shape nobody chose"


def test_choosing_an_icon_does_not_turn_it_into_a_blob(page):
    """A glyph is drawn on a 16-unit grid blown up by five or more, so the
    flat "3" that thickened a selected rectangle is 3 times THAT here. Each
    body carries the two widths it wants instead."""
    pg, errors, _ = page
    _open_diagrams(pg)
    sid = _add(pg, "switch")                       # added, and therefore chosen
    units = pg.eval_on_selector(f'.dshape[data-id="{sid}"] .dbody', """e => {
        const m = e.transform.baseVal.consolidate();
        return parseFloat(e.getAttribute('stroke-width')) * (m ? m.matrix.a : 1);
    }""")
    assert 1.4 < units < 3.5, (
        f"the chosen icon is stroked at {units:.1f} drawing units")


def test_the_export_leaves_out_the_invisible_furniture(page, tmp_path):
    pg, errors, _ = page
    _open_diagrams(pg)
    with pg.expect_download() as got:
        pg.click("#diag-svg-btn")
    out = tmp_path / "furniture.svg"
    got.value.save_as(str(out))
    text = out.read_text(encoding="utf-8")
    for junk in ('class="dhitbox"', 'class="dselbox"', 'transparent'):
        assert junk not in text, f"{junk} went into the exported drawing"


# ------------------------------------------------------------------ zooming

def _zoom(pg):
    return pg.evaluate("() => dZoom")


def test_there_are_buttons_to_zoom_in_and_out(page):
    """The wheel has always zoomed this canvas. A gesture with no button and
    no reading on screen is a gesture nobody finds -- reported as "there is no
    zoom in or out"."""
    pg, errors, _ = page
    _open_diagrams(pg)
    pg.click("#diag-fit")
    start = _zoom(pg)
    pg.click("#diag-in")
    assert _zoom(pg) > start, "the zoom-in button did not zoom in"
    pg.click("#diag-out")
    pg.click("#diag-out")
    assert _zoom(pg) < start, "the zoom-out button did not zoom out"
    assert not errors, errors


def test_the_zoom_reading_says_what_the_zoom_is(page):
    pg, errors, _ = page
    _open_diagrams(pg)
    pg.click("#diag-in")
    shown = pg.eval_on_selector("#diag-zoom", "e => e.textContent")
    assert shown == f"{round(_zoom(pg) * 100)}%", (
        f"the canvas is at {_zoom(pg)} and the toolbar says {shown}")


def test_the_reading_follows_the_wheel_too(page):
    """Not just the buttons: the wheel was the only way to zoom before, and a
    reading that only the buttons update is a reading that lies."""
    pg, errors, _ = page
    _open_diagrams(pg)
    pg.click("#diag-fit")
    before = pg.eval_on_selector("#diag-zoom", "e => e.textContent")
    box = _grab(pg, "#diag-canvas")
    pg.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    pg.mouse.wheel(0, -240)
    pg.wait_for_timeout(120)
    after = pg.eval_on_selector("#diag-zoom", "e => e.textContent")
    assert after != before, f"the wheel zoomed and the reading stayed at {before}"
    assert after == f"{round(_zoom(pg) * 100)}%", after


def _outside(pg):
    """How many shapes are not wholly inside what the canvas is showing."""
    return pg.eval_on_selector_all("#diag-svg .dshape", """els => {
        const vb = document.querySelector('#diag-svg')
          .getAttribute('viewBox').split(' ').map(Number);
        return els.filter(e => {
          const b = e.getBBox();
          return b.x < vb[0] || b.y < vb[1]
              || b.x + b.width > vb[0] + vb[2] || b.y + b.height > vb[1] + vb[3];
        }).length;
    }""")


def test_fit_puts_the_whole_drawing_back_on_screen(page):
    """With two shapes most of a canvas apart, so that zooming in genuinely
    pushes one off and Fit has something to undo. Written against whatever
    the earlier tests had left lying around, it passed against a Fit that
    ignored the drawing and zoomed to a fixed 250%: that cluster of shapes
    was small enough to fit on screen either way."""
    pg, errors, _ = page
    _open_diagrams(pg)
    pg.evaluate("""() => {
      dDoc.shapes.push(
        {id: 'farleft', kind: 'server', label: 'left', x: 40, y: 60, w: 120, h: 108},
        {id: 'farright', kind: 'server', label: 'right', x: 2180, y: 1280, w: 120, h: 108});
      dSel = null; dRender();
    }""")
    pg.click("#diag-fit")
    assert _outside(pg) == 0, "Fit left part of the drawing off screen"
    pg.click("#diag-in")
    pg.click("#diag-in")
    assert _outside(pg) > 0, "zooming in twice pushed nothing off screen"
    pg.click("#diag-fit")
    assert _outside(pg) == 0, "Fit did not bring the drawing back"
    assert not errors, errors


# ------------------------------------------------ the toggle that flips it

def test_the_toggle_actually_flips_the_console(page):
    """Reported as "There's no dark mode". The console has followed
    <html data-theme> since it was written, and had no control to change it --
    on a browser that prefers light, a console that could not be made dark.

    This clicks the real button rather than setting the attribute, which is
    what every other theme test in this file does and what let a missing
    toggle go unnoticed."""
    pg, errors, _ = page
    _open_diagrams(pg)
    before = pg.evaluate("() => document.documentElement.getAttribute('data-theme')")
    pg.click("#theme")
    pg.wait_for_function("b => document.documentElement.getAttribute('data-theme') !== b",
                         arg=before)
    after = pg.evaluate("() => document.documentElement.getAttribute('data-theme')")
    assert {before, after} == {"light", "dark"}, f"{before} -> {after}"
    assert not errors, errors


def test_the_choice_is_remembered_under_the_one_shared_key(page):
    """`sysible-theme`, which every Sysible console reads -- so flipping it
    here flips the Controller and SLEP too."""
    pg, errors, _ = page
    _open_diagrams(pg)
    now = pg.evaluate("() => document.documentElement.getAttribute('data-theme')")
    stored = pg.evaluate("() => localStorage.getItem('sysible-theme')")
    assert stored == now, f"the page is {now} and storage says {stored}"


def test_the_drawing_repaints_when_the_toggle_is_used(page):
    """The canvas carries its own two palettes and watches the attribute. A
    toggle that flips the page and leaves a black rectangle in the middle of a
    white one is not a toggle anybody wants."""
    pg, errors, _ = page
    _open_diagrams(pg)
    first = _paint(pg)
    pg.click("#theme")
    pg.wait_for_function("p => { const s = document.querySelector('#diag-svg');"
                         " return s && s.style.background !== p; }", arg=first)
    assert _paint(pg) != first
    pg.click("#theme")          # and back, so the file leaves the theme it found
    pg.wait_for_function("p => { const s = document.querySelector('#diag-svg');"
                         " return s && s.style.background === p; }", arg=first)


def test_the_icon_says_which_way_it_will_go(page):
    """Both icons are in the markup and CSS shows one. If both showed, or
    neither, the button is a mystery."""
    pg, errors, _ = page
    _open_diagrams(pg)
    shown = pg.eval_on_selector_all(
        "#theme svg",
        "els => els.filter(e => getComputedStyle(e).display !== 'none').length")
    assert shown == 1, f"{shown} icons are showing on the theme button"


# ------------------------------------------------------ one colour per kind

def _kinds_and_palette(pg, theme):
    return pg.evaluate("""t => {
        const pal = t === 'light' ? DINK_LIGHT : DINK_DARK;
        const out = {};
        for (const [k, v] of Object.entries(SHAPE_KINDS)) out[k] = [v.tone, pal[v.tone] || null];
        return out;
    }""", theme)


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_no_two_kinds_are_the_same_colour(page, theme):
    """Five kinds -- server, hypervisor, vm, container, service -- shared one
    blue tone, so the commonest things on a diagram were all the same colour
    and only a small drawing told them apart. Reported as "why is every node
    blue? they should all be different colors"."""
    pg, errors, _ = page
    _open_diagrams(pg)
    seen = {}
    for kind, (tone, ink) in sorted(_kinds_and_palette(pg, theme).items()):
        assert ink, f"{kind} has no colour of its own in the {theme} palette"
        assert ink["stroke"] not in seen, (
            f"in {theme}, {kind} is drawn exactly the colour of {seen[ink['stroke']]}")
        seen[ink["stroke"]] = kind
    assert not errors, errors


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_every_kind_has_a_colour_in_both_themes(page, theme):
    """A kind missing from one palette falls back to `box` and goes quietly
    grey in that theme only -- which nobody sees until they switch."""
    pg, errors, _ = page
    _open_diagrams(pg)
    missing = [k for k, (tone, ink) in _kinds_and_palette(pg, theme).items() if not ink]
    assert not missing, f"no {theme} colour for: {', '.join(sorted(missing))}"


def test_the_colour_is_on_the_shape_not_just_in_the_palette(page):
    """The palette could be perfect and the renderer still reach for one tone."""
    pg, errors, _ = page
    _open_diagrams(pg)
    strokes = {}
    for kind in ("server", "firewall", "store", "user"):
        sid = _add(pg, kind)
        strokes[kind] = pg.eval_on_selector(f'.dshape[data-id="{sid}"] .dbody',
                                            "e => e.getAttribute('stroke')")
    assert len(set(strokes.values())) == len(strokes), f"drawn the same colour: {strokes}"


# ------------------------------------------------ the toolbar has no duplicates

def test_no_shortcut_duplicates_what_add_already_does(page):
    """Reported as "Why is there a server button when you can just select it".
    The picker is built from SHAPE_KINDS and defaults to its first entry, and
    Add adds whatever the picker says -- so a shortcut for THAT kind is a
    second button doing the first button's job."""
    pg, errors, _ = page
    _open_diagrams(pg)
    # options[0], not .value: earlier tests leave the picker on whatever they
    # last added, and reading THAT asks "is there a shortcut for the kind I
    # happen to have selected", which is a different and far weaker question.
    # Written that way first, it passed with the Server button put back.
    default = pg.eval_on_selector("#diag-kind", "e => e.options[0].value")
    shortcuts = pg.eval_on_selector_all(
        "#diag-palette button", "els => els.map(e => e.id.replace('diag-add-', ''))")
    assert default not in shortcuts, (
        f"there is a {default} button sitting next to an Add button that "
        f"already adds a {default}: {shortcuts}")


def test_a_shortcut_leaves_the_picker_alone(page):
    """Which is the whole reason Zone and Note keep a button: drop a boundary
    or a caption and carry straight on adding what you were adding."""
    pg, errors, _ = page
    _open_diagrams(pg)
    pg.select_option("#diag-kind", "firewall")
    pg.click("#diag-add-note")
    assert pg.eval_on_selector("#diag-kind", "e => e.value") == "firewall", (
        "the shortcut changed what the picker was set to")
    sid = pg.evaluate("() => dSel && dSel.id")
    assert pg.evaluate("id => dShape(id).kind", sid) == "note", (
        "the Note button added something that is not a note")


# ------------------------------------------------- the shape of a connection

@pytest.fixture(scope="module")
def stacked(page):
    """Two shapes one above the other and two side by side, in a diagram of
    their own: the two arrangements a route has to handle differently."""
    pg, errors, _ = page
    _open_diagrams(pg)
    pg.once("dialog", lambda d: d.accept("Shapes of things"))
    pg.click("#diag-new")
    pg.wait_for_function(
        "() => document.querySelector('#diag-pick').selectedOptions[0].text"
        " === 'Shapes of things'")
    pg.evaluate("""() => {
      const S = (id, k, l, x, y) => {
        const spec = SHAPE_KINDS[k];
        return {id: id, kind: k, label: l, x: x, y: y, w: spec.w, h: spec.h};
      };
      dDoc.shapes = [S('top', 'router', 'Border router', 400, 100),
                     S('bottom', 'firewall', 'Edge firewall', 400, 360),
                     S('left', 'server', 'arch-1', 150, 640),
                     S('right', 'store', 'Postgres', 700, 640),
                     // A pair that genuinely TURNS. The two above do not any
                     // more: each is perfectly aligned with its partner, and
                     // an aligned pair is now drawn as one straight line --
                     // which is the point of the straightening, and left the
                     // rounding test with no corner to look at.
                     S('away', 'vm', 'elsewhere', 980, 980)];
      dDoc.edges = [{id: 'down', from: 'top', to: 'bottom', label: ''},
                    {id: 'across', from: 'left', to: 'right', label: ''},
                    {id: 'corner', from: 'right', to: 'away', label: ''}];
      dSel = null; dRender(); dFit();
    }""")
    return pg, errors


@pytest.mark.parametrize("eid", ["down", "across"])
def test_a_connector_runs_only_in_straight_lines(stacked, eid):
    """Right angles, asked for in as many words. Every leg of a route is
    horizontal or vertical -- a leg that is neither is a diagonal, which is
    what this replaced."""
    pg, errors = stacked
    legs = pg.evaluate("""(id) => {
      const g = dEdgeGeom(dDoc.edges.find(e => e.id === id));
      const out = [];
      for (let i = 1; i < g.pts.length; i++) {
        out.push({dx: Math.abs(g.pts[i].x - g.pts[i-1].x),
                  dy: Math.abs(g.pts[i].y - g.pts[i-1].y)});
      }
      return out;
    }""", eid)
    assert legs, f"{eid} has no route at all"
    for i, leg in enumerate(legs):
        assert leg["dx"] < 0.5 or leg["dy"] < 0.5, (
            f"leg {i} of {eid} runs {leg['dx']:.0f} across and {leg['dy']:.0f} "
            "down at once, which is a diagonal")
    assert not errors, errors


def test_a_connector_starts_clear_of_the_words(stacked):
    """The kind is written across the top of a shape and the name across the
    bottom. A line leaving the bottom of the DRAWING runs straight down
    through the name -- the same complaint in a tidier direction."""
    pg, errors = stacked
    clear = pg.evaluate("""() => {
      const g = dEdgeGeom(dDoc.edges.find(e => e.id === 'down'));
      const a = dShape('top'), b = dShape('bottom');
      return {leaves: g.p1.y - (a.y + a.h), arrives: b.y - g.p2.y,
              startedBelowName: g.p1.y >= a.y + a.h - 0.5,
              endedAboveKind: g.p2.y <= b.y + 0.5};
    }""")
    assert clear["startedBelowName"], (
        f"the line starts inside the shape it is leaving: {clear}")
    assert clear["endedAboveKind"], (
        f"the line ends inside the shape it is entering: {clear}")


def test_a_sideways_connector_leaves_the_drawing_itself(stacked):
    """The sides of a shape have nothing written on them, so there the line
    can come from the drawing and look attached to it rather than floating
    away from a box nobody can see."""
    pg, errors = stacked
    at = pg.evaluate("""() => {
      const g = dEdgeGeom(dDoc.edges.find(e => e.id === 'across'));
      const r = dArtRect(dShape('left'));
      return {dx: Math.abs(g.p1.x - (r.x + r.w)), dy: Math.abs(g.p1.y - (r.y + r.h / 2))};
    }""")
    assert at["dx"] < 1 and at["dy"] < 1, (
        f"a sideways route does not start at the edge of the drawing: {at}")


def test_the_corners_are_rounded(stacked):
    """A right-angled route with square corners is a staircase; the rounding
    is most of what makes it read as one line.

    On 'corner', not 'across'. Both of the original pairs are exactly aligned,
    so both are now drawn straight — this used to read a corner out of a route
    that had one only because nothing had straightened it."""
    pg, errors = stacked
    d = pg.evaluate("""() => dEdgeGeom(dDoc.edges.find(e => e.id === 'corner')).d""")
    assert "Q" in d, f"no rounded corner in a route that turns: {d}"


@pytest.mark.parametrize("eid", ["down", "across"])
def test_an_aligned_pair_is_drawn_as_one_straight_line(stacked, eid):
    """Both pairs in this fixture are exactly aligned — one vertically, one
    horizontally — and a straight line is what an operator means by putting
    them there."""
    pg, errors = stacked
    d = pg.evaluate("(id) => dEdgeGeom(dDoc.edges.find(e => e.id === id)).d", eid)
    assert "Q" not in d, f"an aligned pair was drawn with a corner in it: {d}"


# ---------------------------------------------------------------------------
# Connect, pressed first
# ---------------------------------------------------------------------------
#
#     "This says choose a shape but I don't see any shapes."
#
# Sent with a screenshot of this canvas holding three VMs, one of them visibly
# selected, showing TWO instructions at once: an amber "Select the shape to
# connect FROM first." above a toolbar reading "Now click the shape to connect
# it to."
#
# Two faults, and the second is why the first was ever seen. Pressing Connect
# without a selection was a REFUSAL rather than an action, so the button's own
# invitation was a dead end unless you already knew the order. And a notice,
# once shown, was never taken down — so the refusal from that first press sat
# there while the toolbar, after a second press, said the opposite.
#
# The word is the third: nothing this console draws is called a shape. The
# picker offers Server, VM, Router, Zone, Note.

def _hint(pg):
    return pg.eval_on_selector("#diag-hint", "e => e.textContent")


def _notices(pg):
    return pg.eval_on_selector("#msgs", "e => e.textContent.trim()")


def test_connect_can_be_pressed_before_anything_is_chosen(page):
    """The reported dead end. Pressing it with nothing selected used to refuse
    and do nothing; it arms, and the hint says what to click."""
    pg, errors, _ = page
    _open_diagrams(pg)
    pg.keyboard.press("Escape")                  # nothing selected
    pg.click("#diag-connect")
    assert pg.get_attribute("#diag-connect", "aria-pressed") == "true", \
        "Connect did not arm when pressed with nothing selected"
    assert "where the line starts" in _hint(pg), _hint(pg)
    assert "FROM first" not in _notices(pg), _notices(pg)
    pg.keyboard.press("Escape")
    assert not errors, errors


def test_the_two_ends_are_clicked_in_order(page):
    """Press, click where it starts, click where it ends. No prior selection,
    which is the order the button invites and the one that used to fail."""
    pg, errors, _ = page
    _open_diagrams(pg)
    pg.select_option("#diag-kind", "router")
    pg.click("#diag-add")
    pg.select_option("#diag-kind", "firewall")
    pg.click("#diag-add")
    ids = _shapes(pg)
    before = pg.eval_on_selector_all("#diag-svg .dedge", "e => e.length")

    # Pull them apart first. dAdd jitters each new shape by (n % 6) * 18px
    # against a 120px box, so two added in a row overlap almost completely and
    # a click at the centre of the lower one lands on the upper one -- which
    # would make this test pass or fail on stacking order rather than on the
    # thing it is about.
    top = _box(pg, ids[-1])
    pg.mouse.move(top["x"] + top["width"] / 2, top["y"] + top["height"] / 2)
    pg.mouse.down()
    pg.mouse.move(top["x"] + top["width"] / 2 + 260,
                  top["y"] + top["height"] / 2 + 150, steps=10)
    pg.mouse.up()

    pg.keyboard.press("Escape")
    pg.click("#diag-connect")
    a = _box(pg, ids[-2])
    pg.mouse.click(a["x"] + a["width"] / 2, a["y"] + a["height"] / 2)
    # Still armed, and now asking for the other end rather than for the same
    # thing again.
    assert pg.get_attribute("#diag-connect", "aria-pressed") == "true"
    assert "where the line ends" in _hint(pg), _hint(pg)

    b = _box(pg, ids[-1])
    pg.mouse.click(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2)
    after = pg.eval_on_selector_all("#diag-svg .dedge", "e => e.length")
    assert after == before + 1, f"no line was drawn: {before} -> {after}"
    assert pg.get_attribute("#diag-connect", "aria-pressed") == "false", \
        "the button is still lit after the line was drawn"
    assert not errors, errors


def test_the_old_order_still_works(page):
    """Selecting first and then pressing Connect skips a click, and people who
    learned it that way must not have it taken away."""
    pg, errors, _ = page
    _open_diagrams(pg)
    ids = _shapes(pg)
    before = pg.eval_on_selector_all("#diag-svg .dedge", "e => e.length")
    a = _box(pg, ids[0])
    pg.mouse.click(a["x"] + a["width"] / 2, a["y"] + a["height"] / 2)
    pg.click("#diag-connect")
    assert "where the line ends" in _hint(pg), (
        "a selected shape was not taken as the start")
    b = _box(pg, ids[1])
    pg.mouse.click(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2)
    assert pg.eval_on_selector_all("#diag-svg .dedge", "e => e.length") == before + 1
    assert not errors, errors


def test_escape_leaves_connect_mode(page):
    pg, errors, _ = page
    _open_diagrams(pg)
    pg.click("#diag-connect")
    assert pg.get_attribute("#diag-connect", "aria-pressed") == "true"
    pg.keyboard.press("Escape")
    assert pg.get_attribute("#diag-connect", "aria-pressed") == "false"
    assert "where the line" not in _hint(pg), _hint(pg)
    assert not errors, errors


def test_pressing_connect_takes_down_a_stale_notice(page):
    """THE CONTRADICTION IN THE SCREENSHOT. A notice is about one action and
    nothing ever removed it, so a refusal stayed on screen under a toolbar that
    had moved on."""
    pg, errors, _ = page
    _open_diagrams(pg)
    pg.evaluate("() => { const b = document.querySelector('#msgs');"
                " b.innerHTML = '<div class=msg>something from a minute ago</div>'; }")
    assert "minute ago" in _notices(pg)
    pg.click("#diag-connect")
    assert "minute ago" not in _notices(pg), (
        "a notice from an earlier action survived into this one")
    pg.keyboard.press("Escape")
    assert not errors, errors


def test_the_console_never_tells_an_operator_to_click_a_shape():
    """Nothing on this canvas is labelled one. Being told to pick a shape in
    front of three VMs is what produced "I don't see any shapes"."""
    import pathlib
    import re as _re
    src = pathlib.Path(HERE, "backend", "ui.py").read_text(encoding="utf-8")
    # COMMENTS ARE NOT WHAT THE OPERATOR READS, and this file's own comments
    # quote the wording being retired in order to explain why. Strip the block
    # and line comments and the Python ones; what is left is strings, which is
    # what reaches the screen.
    visible = _re.sub(r"/\*.*?\*/", "", src, flags=_re.S)
    visible = _re.sub(r"(?m)^\s*(//|#).*$", "", visible)
    for phrase in ("the shape to connect", "Add a shape", "click the shape",
                   "Select a shape", "Label for this shape"):
        assert phrase not in visible, \
            f"the console still says {phrase!r} to the operator"
    # ...and the internal vocabulary is untouched: these are shapes in the
    # document, and renaming the data model was never the point.
    assert "dDoc.shapes" in src and "SHAPE_KINDS" in src


# ---------------------------------------------------------------------------
# Opening a saved one
# ---------------------------------------------------------------------------
#
#     "There's also no way to open a diagram"
#
# ...sent with a screenshot of the toolbar that opens them. The control was an
# unlabelled <select> at the head of a row reading New, Rename, Note, Saved,
# Delete, Download — so it read as part of that row, and that row has no Open
# in it. The exports beside it had already been given a visible word for
# exactly this reason ("I don't know what the svg and png buttons do"); the
# picker had not.

def test_the_picker_says_what_it_is():
    """A title attribute does not exist on a touchscreen, which is the note
    already written above the export buttons."""
    import pathlib
    src = pathlib.Path(HERE, "backend", "ui.py").read_text(encoding="utf-8")
    bar = src[src.index("id=diag-pick") - 400:src.index("id=diag-pick") + 200]
    assert "seg-label>Open<" in bar, "the diagram picker carries no visible label"


def test_a_saved_diagram_can_be_opened_again(page):
    """The whole loop: make two, draw in one, pick the other, pick the first
    back and find the drawing still there."""
    pg, errors, _ = page
    _open_diagrams(pg)
    _make(pg, "openable-one")
    pg.select_option("#diag-kind", "server")
    pg.click("#diag-add")
    mine = len(_shapes(pg))
    assert mine >= 1
    pg.click("#diag-save")
    pg.wait_for_timeout(300)

    _make(pg, "openable-two")
    pg.wait_for_function("() => document.querySelectorAll('#diag-svg .dshape').length === 0")

    # Back to the first, through the picker.
    first = pg.eval_on_selector(
        "#diag-pick",
        "s => [...s.options].find(o => o.text === 'openable-one').value")
    pg.select_option("#diag-pick", first)
    pg.wait_for_function(
        "n => document.querySelectorAll('#diag-svg .dshape').length === n", arg=mine)
    assert pg.eval_on_selector("#diag-pick", "s => s.selectedOptions[0].text") == "openable-one"
    assert not errors, errors


def test_a_diagram_that_will_not_load_says_so(page):
    """It used to say nothing: the handler was `e => dOpen(...)`, dOpen is
    async and jget throws on a bad reply, so the rejection went nowhere and the
    canvas kept showing the diagram you were leaving. From the outside, a
    picker that does not work."""
    pg, errors, _ = page
    _open_diagrams(pg)
    pg.route("**/api/diagrams/*", lambda r: r.fulfill(status=500, body="nope"))
    try:
        opts = pg.eval_on_selector_all("#diag-pick option", "o => o.map(x => x.value)")
        other = [v for v in opts
                 if v != pg.eval_on_selector("#diag-pick", "s => s.value")]
        assert other, "need a second diagram for this"
        pg.select_option("#diag-pick", other[0])
        pg.wait_for_timeout(400)
        assert "Could not open that diagram" in pg.eval_on_selector("#msgs", "e => e.textContent")
    finally:
        pg.unroute("**/api/diagrams/*")
    assert not errors, errors


# ---------------------------------------------------------------------------
# Straight lines
# ---------------------------------------------------------------------------
#
#     "I can't get a straight line here it's distracting"
#
# Two shapes a few pixels out of line produced a Z — down, across three pixels,
# down again. Not something an operator can fix by dragging either: shapes snap
# to a 10px grid, so ONE STEP out of line is the smallest mistake available and
# it still bent the line.

def _edge_corners(pg, i=0):
    """How many corners the i-th edge's path actually has."""
    return pg.eval_on_selector_all(
        "#diag-svg .dedge path, #diag-svg path.dedge",
        "(els, n) => { const d = (els[n] || els[0]).getAttribute('d') || '';"
        "  return (d.match(/[QL]/g) || []).length; }", arg=i)


def test_two_shapes_one_grid_step_apart_are_joined_by_a_straight_line(page):
    """The reported case. 10px is one grid square — the closest to aligned a
    drag can get without being exactly aligned."""
    pg, errors, _ = page
    _open_diagrams(pg)
    _make(pg, "straight-lines")
    pg.select_option("#diag-kind", "server")
    pg.click("#diag-add")
    pg.select_option("#diag-kind", "container")
    pg.click("#diag-add")
    ids = _shapes(pg)
    assert len(ids) == 2

    # One directly below the other, offset by exactly one grid step.
    pg.evaluate("""(ids) => {
      const a = dShape(ids[0]), b = dShape(ids[1]);
      a.x = 300; a.y = 200; b.x = 310; b.y = 460;
      dMark(true); dRender();
    }""", ids)
    pg.keyboard.press("Escape")
    pg.click("#diag-connect")
    for sid in ids:
        box = _box(pg, sid)
        pg.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    pg.wait_for_timeout(200)

    d = pg.eval_on_selector("#diag-svg .dedge path, #diag-svg path.dedge",
                            "e => e.getAttribute('d')")
    assert d, "no line was drawn"
    # A straight run has one move and one line, and no rounded corner at all.
    assert "Q" not in d, f"the line still bends between two near-aligned shapes: {d}"
    assert not errors, errors


def test_shapes_genuinely_out_of_line_still_get_their_right_angles(page):
    """The straightening is a tolerance, not a licence to draw diagonals. Far
    apart, the route is still the orthogonal one that was asked for."""
    pg, errors, _ = page
    _open_diagrams(pg)
    ids = _shapes(pg)
    pg.evaluate("""(ids) => {
      const a = dShape(ids[0]), b = dShape(ids[1]);
      a.x = 300; a.y = 200; b.x = 700; b.y = 460;
      dMark(true); dRender();
    }""", ids)
    pg.wait_for_timeout(150)
    d = pg.eval_on_selector("#diag-svg .dedge path, #diag-svg path.dedge",
                            "e => e.getAttribute('d')")
    assert "Q" in d, f"a route between two shapes 400px apart went diagonal: {d}"
    # ...and every leg is axis-aligned: no segment moves in both x and y.
    import re as _re
    nums = [float(n) for n in _re.findall(r"-?\d+(?:\.\d+)?", d)]
    pts = list(zip(nums[0::2], nums[1::2]))
    for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
        assert abs(x1 - x2) < 0.5 or abs(y1 - y2) < 0.5, \
            f"a leg of the route is diagonal: {(x1, y1)} -> {(x2, y2)}"
    assert not errors, errors


def test_the_end_handles_sit_on_the_line_that_was_drawn(page):
    """A straightened route moves both ends up to half a grid square to find a
    common centre. dEdgeGeom's p1/p2 are what the arrowhead and the draggable
    end squares are placed on, so if they kept reporting the ORIGINAL anchors
    the handles would float just off their own line — visible, and maddening to
    grab."""
    pg, errors, _ = page
    _open_diagrams(pg)
    ids = _shapes(pg)
    pg.evaluate("""(ids) => {
      const a = dShape(ids[0]), b = dShape(ids[1]);
      a.x = 300; a.y = 200; b.x = 310; b.y = 460;
      delete dDoc.edges[0].bend;
      dMark(true); dRender();
    }""", ids)
    pg.wait_for_timeout(150)
    g = pg.evaluate("() => { const g = dEdgeGeom(dDoc.edges[0]);"
                    "  return {p1: g.p1, p2: g.p2, pts: g.pts}; }")
    assert abs(g["p1"]["x"] - g["pts"][0]["x"]) < 0.01, g
    assert abs(g["p2"]["x"] - g["pts"][-1]["x"]) < 0.01, g
    assert not errors, errors


def test_a_dragged_lane_is_never_straightened_away(page):
    """The middle handle is how somebody asks for a route that is deliberately
    NOT straight. Straightening an aligned pair regardless would take away the
    only way to get one."""
    pg, errors, _ = page
    _open_diagrams(pg)
    ids = _shapes(pg)
    pg.evaluate("""(ids) => {
      const a = dShape(ids[0]), b = dShape(ids[1]);
      a.x = 300; a.y = 200; b.x = 300; b.y = 460;
      dDoc.edges[0].bend = { x: 300, y: 300 };
      dMark(true); dRender();
    }""", ids)
    pg.wait_for_timeout(150)
    d = pg.eval_on_selector("#diag-svg .dedge path, #diag-svg path.dedge",
                            "e => e.getAttribute('d')")
    assert "Q" in d, f"a lane the operator dragged was flattened: {d}"
    assert not errors, errors


# ------------------------------------------ icons you can size and line up
#
# Four complaints, in the order they arrived:
#
#   "There should be a 'Workstation' option"
#   "it's hard to tell if my icons are the same size. I should be able to tell
#    if they are"
#   "I need to enlarge them sometimes so if I do 1 I want to do the others to
#    the same size" / "no not automatically carry to the others"
#   "what about the lines across like visio does"
#
# Every fixture below states w and h outright. Taking them from SHAPE_KINDS
# would make each assertion about the sizes agree with whatever the default
# happens to be -- including a default of zero.


def _lay(pg, shapes):
    """Replace the canvas with exactly these shapes, at a known view.

    dFit() is deliberately NOT used: it picks a zoom from the drawing, and
    every mouse test below converts drawing units into screen pixels. A fixed
    zoom and pan makes that conversion the same one twice running.
    """
    pg.evaluate("""(rows) => {
      dDoc.shapes = rows.map(r => ({
        id: r.id, kind: r.kind, label: r.label === undefined ? '' : r.label,
        x: r.x, y: r.y, w: r.w, h: r.h,
      }));
      dDoc.edges = [];
      dSel = null; dGuides = [];
      dZoom = 1; dPan = {x: 0, y: 0};
      dRender(); dSetView(); dMark(false);
    }""", shapes)


def _at(pg, x, y):
    """Where a point in drawing units lands on screen, by the SVG's own matrix
    -- the inverse of the conversion dPoint() does. Arithmetic on the viewBox
    looks simpler and is wrong, for the reason the editor itself carries a
    comment about: preserveAspectRatio letterboxes the drawing, and the offset
    it adds is not in the viewBox numbers."""
    return pg.evaluate("""(p) => {
      const svg = document.querySelector('#diag-svg');
      const pt = svg.createSVGPoint();
      pt.x = p[0]; pt.y = p[1];
      const q = pt.matrixTransform(svg.getScreenCTM());
      return [q.x, q.y];
    }""", [x, y])


def _geom(pg, shape_id):
    return pg.evaluate("id => { const s = dShape(id); return [s.x, s.y, s.w, s.h]; }",
                       shape_id)


def _figure(pg, shape_id):
    """The size figure drawn for one icon: its text, and whether it is showing.

    Every icon has one and selection reveals it by attribute -- dSelect()
    repaints the selection without rebuilding the canvas, so a figure that
    only existed in a render's markup would never appear at all."""
    return pg.eval_on_selector(
        f'#diag-svg .dsize[data-for="{shape_id}"]',
        "e => [e.textContent, e.getAttribute('opacity')]")


def test_a_workstation_can_be_added(page):
    """Reported as "There should be a 'Workstation' option", against a picker
    offering Server, Hypervisor, VM, Container, Service, Router, Switch,
    Firewall, Load bal., Database, Storage, Cloud, People, Zone, Note and Box
    -- sixteen kinds and nowhere to put somebody's desk."""
    pg, errors, _ = page
    _open_diagrams(pg)
    labels = pg.eval_on_selector_all("#diag-kind option",
                                     "els => els.map(e => e.textContent)")
    assert "Workstation" in labels, labels
    pg.select_option("#diag-kind", "workstation")
    pg.click("#diag-add")
    sid = _shapes(pg)[-1]
    assert pg.evaluate("id => dShape(id).kind", sid) == "workstation"
    paths = pg.eval_on_selector_all(f'.dshape[data-id="{sid}"] g path', "e => e.length")
    assert paths >= 1, "a workstation was drawn with no mark of its own"
    assert not errors, errors


def test_a_workstation_is_not_drawn_as_a_vm(page):
    """The two kinds nearest each other on the sheet: both are screens. The VM
    is a screen on a stand, the workstation a screen with a keyboard under it,
    and the keyboard is a second closed outline the stand does not have.

    test_no_two_kinds_are_drawn_with_the_same_mark already refuses two
    identical paths. This refuses the near miss, which is the one that would
    actually ship."""
    pg, errors, _ = page
    _open_diagrams(pg)
    vm, ws = pg.evaluate("() => [SHAPE_ICONS.vm, SHAPE_ICONS.workstation]")
    assert vm and ws and vm != ws
    assert ws.count("z") > vm.count("z"), (
        f"the workstation {ws!r} has no closed outline the VM {vm!r} lacks")


def test_two_icons_of_one_size_draw_one_size_of_glyph(page):
    """"It's hard to tell if my icons are the same size."

    They WERE the same size. dArtRect reserved only the label lines the name
    happened to take, so a name that wrapped to two lines shrank the drawing
    inside an identically sized box -- two icons, both declaring 120x140, one
    called web-1 and one called a name that wraps, drew glyphs seventeen units
    apart."""
    pg, errors, _ = page
    _open_diagrams(pg)
    _make(pg, "Same size")
    _lay(pg, [{"id": "short", "kind": "server", "label": "web-1",
               "x": 200, "y": 200, "w": 120, "h": 140},
              {"id": "long", "kind": "server", "label": "arch lab one sysible lan",
               "x": 600, "y": 200, "w": 120, "h": 140}])
    # The fixture only means anything if the long name really does wrap.
    assert pg.evaluate(
        "() => dWrap('arch lab one sysible lan', 110, 2).length") == 2, \
        "the long name fits on one line, so this proves nothing"
    a = pg.evaluate("() => dArtRect(dShape('short'))")
    b = pg.evaluate("() => dArtRect(dShape('long'))")
    assert abs(a["h"] - b["h"]) < 0.01 and abs(a["w"] - b["w"]) < 0.01, (a, b)
    # And on the page, not only in the arithmetic that feeds it.
    hs = pg.eval_on_selector_all("#diag-svg .dbody",
                                 "els => els.map(e => e.getBoundingClientRect().height)")
    assert len(hs) == 2 and abs(hs[0] - hs[1]) < 1.0, hs
    assert not errors, errors


def test_a_selected_icon_says_what_size_it_is(page):
    """The eye cannot do it: eight units of height is invisible at any sensible
    zoom. The figures go on the canvas, and the tick answers the question as it
    was asked -- every other icon in the drawing is this size."""
    pg, errors, _ = page
    _open_diagrams(pg)
    _lay(pg, [{"id": "a", "kind": "server", "label": "web-1",
               "x": 200, "y": 200, "w": 120, "h": 140},
              {"id": "b", "kind": "server", "label": "web-2",
               "x": 600, "y": 200, "w": 120, "h": 140}])
    assert _figure(pg, "a")[1] == "0", "a figure was showing with nothing selected"
    pg.evaluate("() => dSelect('shape', 'a')")
    txt, shown = _figure(pg, "a")
    assert shown == "1", "selecting the icon did not reveal its size"
    assert txt.startswith("120 \u00d7 140"), txt
    assert "\u2713" in txt, f"the other icon is this size and nothing said so: {txt!r}"
    assert _figure(pg, "b")[1] == "0", "every icon's figure was showing at once"
    assert not errors, errors


def test_the_tick_goes_when_another_icon_is_a_different_size(page):
    """Which is the whole point of it. A tick that is always there says
    nothing."""
    pg, errors, _ = page
    _open_diagrams(pg)
    _lay(pg, [{"id": "a", "kind": "server", "label": "web-1",
               "x": 200, "y": 200, "w": 120, "h": 140},
              {"id": "b", "kind": "server", "label": "web-2",
               "x": 600, "y": 200, "w": 120, "h": 108}])
    pg.evaluate("() => dSelect('shape', 'a')")
    txt, shown = _figure(pg, "a")
    assert shown == "1" and txt.startswith("120 \u00d7 140"), (txt, shown)
    assert "\u2713" not in txt, f"an icon 32 units shorter was called a match: {txt!r}"
    assert not errors, errors


def test_a_zone_is_not_compared_with_the_icons(page):
    """A zone is a container sized to what it holds and a note is sized to its
    words. Telling somebody their zone does not match their servers answers a
    question nobody asked."""
    pg, errors, _ = page
    _open_diagrams(pg)
    _lay(pg, [{"id": "a", "kind": "server", "label": "web-1",
               "x": 200, "y": 200, "w": 120, "h": 140},
              {"id": "z", "kind": "zone", "label": "DMZ",
               "x": 150, "y": 150, "w": 320, "h": 220}])
    pg.evaluate("() => dSelect('shape', 'a')")
    txt, shown = _figure(pg, "a")
    assert shown == "1"
    assert "\u2713" not in txt, (
        "a lone icon was ticked as matching -- there is nothing to match")
    assert "different size" not in pg.inner_text("#diag-hint"), pg.inner_text("#diag-hint")
    # And the zone carries no size figure at all.
    assert pg.eval_on_selector_all('#diag-svg .dsize[data-for="z"]',
                                   "e => e.length") == 0
    assert not errors, errors


def test_the_hint_says_whether_the_others_agree(page):
    pg, errors, _ = page
    _open_diagrams(pg)
    _lay(pg, [{"id": "a", "kind": "server", "label": "web-1",
               "x": 200, "y": 200, "w": 120, "h": 140},
              {"id": "b", "kind": "server", "label": "web-2",
               "x": 600, "y": 200, "w": 120, "h": 140},
              {"id": "c", "kind": "server", "label": "web-3",
               "x": 1000, "y": 200, "w": 120, "h": 140}])
    pg.evaluate("() => dSelect('shape', 'a')")
    assert "same size as the other 2 icons" in pg.inner_text("#diag-hint"), \
        pg.inner_text("#diag-hint")
    pg.evaluate("() => { dShape('c').h = 108; dRender(); dSelect('shape', 'a'); }")
    hint = pg.inner_text("#diag-hint")
    assert "1 icon is a different size" in hint, hint
    assert "Match size" in hint, hint
    assert not errors, errors


def test_match_size_gives_every_icon_the_selected_ones_size(page):
    """"I need to enlarge them sometimes so if I do 1 I want to do the others
    to the same size." Pressed, on the selected icon."""
    pg, errors, _ = page
    _open_diagrams(pg)
    _lay(pg, [{"id": "a", "kind": "server", "label": "web-1",
               "x": 200, "y": 200, "w": 160, "h": 180},
              {"id": "b", "kind": "router", "label": "edge",
               "x": 600, "y": 200, "w": 120, "h": 140},
              {"id": "c", "kind": "workstation", "label": "desk",
               "x": 1000, "y": 200, "w": 120, "h": 108},
              {"id": "z", "kind": "zone", "label": "DMZ",
               "x": 150, "y": 600, "w": 320, "h": 220},
              {"id": "n", "kind": "note", "label": "a caption",
               "x": 700, "y": 600, "w": 190, "h": 80}])
    zone_was, note_was = _geom(pg, "z"), _geom(pg, "n")
    pg.evaluate("() => dSelect('shape', 'a')")
    assert not pg.eval_on_selector("#diag-match", "e => e.disabled"), \
        "Match size is dead with an icon selected and two others to apply it to"
    pg.click("#diag-match")
    for sid in ("a", "b", "c"):
        assert _geom(pg, sid)[2:] == [160, 180], (sid, _geom(pg, sid))
    assert _geom(pg, "z") == zone_was, "the zone was resized to an icon"
    assert _geom(pg, "n") == note_was, "the note was resized to an icon"
    assert pg.inner_text("#diag-save") == "Save *", "the change was not marked unsaved"
    assert "\u2713" in _figure(pg, "a")[0], _figure(pg, "a")
    assert not errors, errors


def test_match_size_is_dead_with_nothing_to_match(page):
    """One icon on the canvas and there is nothing for the button to do. A live
    button that does nothing is what the Server button and the old Connect
    refusal were both fixed for."""
    pg, errors, _ = page
    _open_diagrams(pg)
    _lay(pg, [{"id": "a", "kind": "server", "label": "web-1",
               "x": 200, "y": 200, "w": 120, "h": 140},
              {"id": "z", "kind": "zone", "label": "DMZ",
               "x": 150, "y": 150, "w": 320, "h": 220}])
    pg.evaluate("() => dSelect('shape', 'a')")
    assert pg.eval_on_selector("#diag-match", "e => e.disabled"), \
        "Match size offered itself with one icon and a zone on the canvas"
    pg.evaluate("() => dSelect(null)")
    assert pg.eval_on_selector("#diag-match", "e => e.disabled")
    assert not errors, errors


def test_resizing_one_icon_leaves_the_others_alone(page):
    """"No not automatically carry to the others." Match size exists so that a
    drag never has to: the corner changes the icon under the pointer and
    nothing else on the canvas."""
    pg, errors, _ = page
    _open_diagrams(pg)
    _lay(pg, [{"id": "a", "kind": "server", "label": "web-1",
               "x": 200, "y": 200, "w": 120, "h": 140},
              {"id": "b", "kind": "server", "label": "web-2",
               "x": 900, "y": 700, "w": 120, "h": 140}])
    before = _geom(pg, "b")
    pg.evaluate("() => dSelect('shape', 'a')")
    hx, hy = _at(pg, 320, 340)
    pg.mouse.move(hx, hy)
    pg.mouse.down()
    pg.mouse.move(hx + 60, hy + 60, steps=6)
    pg.mouse.up()
    assert _geom(pg, "a")[2] > 120, "the drag did not resize the icon it was on"
    assert _geom(pg, "b") == before, f"the other icon followed: {_geom(pg, 'b')}"
    assert not errors, errors


def test_a_corner_drag_can_land_on_the_size_another_icon_already_is(page):
    """108 -- the height every icon used to be -- is not on the ten-unit grid
    the corner rounds to, so a dragged icon could reach 110 and 100 and never
    108 again. Every diagram saved before the default moved still holds 108s,
    and matching one by hand was impossible rather than fiddly."""
    pg, errors, _ = page
    _open_diagrams(pg)
    _lay(pg, [{"id": "new", "kind": "server", "label": "web-1",
               "x": 200, "y": 200, "w": 120, "h": 140},
              {"id": "old", "kind": "server", "label": "web-2",
               "x": 900, "y": 700, "w": 120, "h": 108}])
    pg.evaluate("() => dSelect('shape', 'new')")
    hx, hy = _at(pg, 320, 340)
    pg.mouse.move(hx, hy)
    pg.mouse.down()
    pg.mouse.move(hx + 40, hy + 40, steps=5)      # clear the three-pixel slop
    tx, ty = _at(pg, 320, 312)                    # four units short of 108 tall
    pg.mouse.move(tx, ty, steps=3)
    pg.mouse.up()
    assert _geom(pg, "new")[2:] == [120, 108], (
        f"a drag four units off the other icon's 120x108 landed on "
        f"{_geom(pg, 'new')[2:]}")
    assert not errors, errors


def test_dragging_a_shape_puts_up_the_line_it_lines_up_with(page):
    """"What about the lines across like visio does." Drawn while the drag
    holds and taken down when it ends."""
    pg, errors, _ = page
    _open_diagrams(pg)
    _lay(pg, [{"id": "a", "kind": "server", "label": "web-1",
               "x": 400, "y": 200, "w": 120, "h": 140},
              {"id": "b", "kind": "server", "label": "web-2",
               "x": 404, "y": 700, "w": 120, "h": 140}])
    cx, cy = _at(pg, 464, 770)
    pg.mouse.move(cx, cy)
    pg.mouse.down()
    pg.mouse.move(cx + 40, cy, steps=5)
    # Back where it started: four units off the other shape's left edge, which
    # is inside the pull and nothing the grid would reach.
    pg.mouse.move(cx, cy, steps=3)
    up = pg.eval_on_selector_all("#diag-svg .dguide", "els => els.length")
    x_now = _geom(pg, "b")[0]
    pg.mouse.up()
    assert up >= 1, "nothing was drawn to say the two had lined up"
    assert x_now == 400, f"the drag did not lock on to the other left edge: {x_now}"
    assert pg.eval_on_selector_all("#diag-svg .dguide", "els => els.length") == 0, \
        "the guide stayed up after the drag ended"
    assert not errors, errors


def test_two_icons_can_be_put_on_one_centre_line(page):
    """The thing the grid cannot do, and the reason this is not simply a finer
    grid. A 140-tall icon beside a 108-tall one can only be centred on it by
    snapping to the centre itself: the 108 one's middle is 54 units down, so
    the 140 one has to sit at a y the grid does not offer."""
    pg, errors, _ = page
    _open_diagrams(pg)
    _lay(pg, [{"id": "a", "kind": "server", "label": "web-1",
               "x": 300, "y": 300, "w": 120, "h": 108},
              {"id": "b", "kind": "server", "label": "web-2",
               "x": 900, "y": 500, "w": 120, "h": 140}])
    # a's middle is at 354, so b must sit at 284 to share it -- not a multiple
    # of ten, and not near any of a's three y anchors (300, 354, 408).
    cx, cy = _at(pg, 960, 570)                 # the middle of b where it starts
    pg.mouse.move(cx, cy)
    pg.mouse.down()
    pg.mouse.move(cx, cy + 40, steps=5)        # clear the slop
    tx, ty = _at(pg, 960, 357)                 # three units off the centre match
    pg.mouse.move(tx, ty, steps=3)
    guides = pg.eval_on_selector_all("#diag-svg .dguide", "els => els.length")
    pg.mouse.up()
    y = _geom(pg, "b")[1]
    assert y == 284, f"b sits at {y}, so its middle is {y + 70} and a's is 354"
    assert guides >= 1, "the centres met and no line said so"
    assert not errors, errors


def test_the_guides_and_the_size_figures_stay_out_of_an_export(page):
    """Both are editing furniture, like the handles and the connection points.
    A dashed amber line across somebody's slide is not a diagram."""
    pg, errors, _ = page
    _open_diagrams(pg)
    _lay(pg, [{"id": "a", "kind": "server", "label": "web-1",
               "x": 300, "y": 300, "w": 120, "h": 140},
              {"id": "b", "kind": "server", "label": "web-2",
               "x": 900, "y": 300, "w": 120, "h": 140}])
    markup = pg.evaluate("""() => {
      dGuides = [{axis: 'x', at: 300, a: 300, b: 440}];
      dSelect('shape', 'a');
      const out = dSvgMarkup(true);
      dGuides = [];
      return out;
    }""")
    assert "dguide" not in markup, "a guide went out in the export"
    assert "dsize" not in markup, "a size figure went out in the export"
    assert "dhandle" not in markup
    pg.evaluate("() => dRender()")
    assert not errors, errors


def test_two_kinds_of_one_size_draw_marks_of_one_size(page):
    """The other half of "it's hard to tell if my icons are the same size", and
    the half a figure under the shape cannot answer: the figures agreed while
    the drawings did not.

    Every mark is drawn on a 16-unit grid and they do not fill it equally --
    the router is a circle touching all four edges, the server a rack inset on
    every side, the workstation a monitor over a keyboard with air above and
    below. Scaled by one factor, three icons at an identical 120x140 read as
    three different sizes."""
    pg, errors, _ = page
    _open_diagrams(pg)
    _lay(pg, [{"id": "a", "kind": "server", "label": "web-1",
               "x": 200, "y": 200, "w": 120, "h": 140},
              {"id": "b", "kind": "workstation", "label": "desk",
               "x": 500, "y": 200, "w": 120, "h": 140},
              {"id": "c", "kind": "router", "label": "edge",
               "x": 800, "y": 200, "w": 120, "h": 140},
              {"id": "d", "kind": "balancer", "label": "lb-1",
               "x": 1100, "y": 200, "w": 120, "h": 140}])
    marks = pg.eval_on_selector_all("#diag-svg .dbody", """els => els.map(e => {
        const r = e.getBoundingClientRect();
        return [r.width, r.height];
    })""")
    assert len(marks) == 4, marks
    # Uniform scale, so a wide mark fills the width and a tall one the height:
    # what must agree is the LONGER side, which is the square they are fitted
    # into. Before this, the server's was 29% smaller than the router's.
    longest = [max(w, h) for w, h in marks]
    assert max(longest) - min(longest) < 2.0, (
        f"four icons of one size drew marks of {[round(x) for x in longest]}")
    # And none of them is a thumbnail in the middle of its box.
    art = pg.evaluate("() => dArtRect(dShape('a')).h")
    scale = pg.eval_on_selector('.dshape[data-id="a"] .dhitbox',
                                "e => e.getBoundingClientRect().height") / 140
    assert min(longest) >= art * scale * 0.9, (
        f"the marks are {min(longest):.0f} in a {art * scale:.0f} square")
    assert not errors, errors
