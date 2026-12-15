"""Starting a drawing from the fleet that is actually there.

The thing a drawing tool bolted onto a fleet console can do that a drawing tool
cannot. /api/topology already correlates hosts into environments, subnets and
hypervisor/guest nesting for the Fleet Topology view; "From fleet" turns that
answer into shapes.

The server half of that is already covered (test_topology_is_fetched_together,
test_fleet). What is new, and what this drives, is the client: the layout, and
above all the MERGE -- because seeding is meant to be a sync rather than a
paste. Pressing it twice must not duplicate the fleet, must not undo the
rearranging somebody did, and must not touch anything hand-drawn. Each of those
is a separate test below, because each one quietly ruins a diagram somebody
spent time on.

The topology response is stubbed at the browser boundary rather than by running
a fake Controller: these tests are about what the console does with an answer,
and the code that fetches it has its own tests.

Run: pytest visualizer/tests/
"""
import json
import os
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

# A small fleet with every shape of the problem in it: a controller, a
# hypervisor with a guest, a second environment, and a host with no environment
# at all so the grouping fallback is exercised.
FLEET = {
    "nodes": [
        {"id": "h1", "label": "sysibleworkstation", "env": "prod", "ip": "172.16.100.135",
         "subnet": "172.16.100.0/24", "isController": True, "hypervisor": "kvm", "vms": 2},
        {"id": "h2", "label": "sysible-server", "env": "prod", "ip": "172.16.100.138",
         "subnet": "172.16.100.0/24", "isController": False},
        {"id": "h3", "label": "rocky-local-1", "env": "prod", "ip": "192.168.122.21",
         "subnet": "192.168.122.0/24", "isController": False},
        {"id": "h4", "label": "edge-build-1", "env": "lab", "ip": "172.16.100.44",
         "subnet": "172.16.100.0/24", "isController": False},
        {"id": "h5", "label": "orphan-1", "env": "", "ip": "", "subnet": "",
         "isController": False},
    ],
    "parents": {"rocky-local-1": "sysibleworkstation"},
    "counts": {}, "errors": [], "notes": [],
}


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    data = tmp_path_factory.mktemp("seed")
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
    import urllib.request
    for _ in range(100):
        if proc.poll() is not None:
            raise AssertionError("uvicorn died:\n"
                                 + proc.stdout.read().decode("utf-8", "replace"))
        try:
            urllib.request.urlopen(base + "/api/health", timeout=0.5).read()
            break
        except Exception:
            time.sleep(0.1)
    else:
        proc.kill()
        raise AssertionError("uvicorn never answered")
    yield base
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


@pytest.fixture()
def canvas(server):
    """A fresh page with a fresh diagram and a stubbed fleet, per test.

    Not module-scoped: these tests seed, move things and seed again, and sharing
    one canvas between them would make each one depend on the last.
    """
    from playwright.sync_api import sync_playwright
    state = {"fleet": FLEET}
    with sync_playwright() as p:
        b = p.chromium.launch(executable_path=chromium_path(),
                              args=["--no-sandbox", "--disable-dev-shm-usage"])
        ctx = b.new_context(viewport={"width": 1500, "height": 950})
        pg = ctx.new_page()
        errors = []
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.route("**/api/topology*", lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps(state["fleet"])))
        pg.goto(server + "/")
        pg.wait_for_selector("#home-grid .vcard")
        pg.get_by_text("Architecture diagrams").first.click()
        pg.wait_for_selector("#diag:not([hidden])")
        pg.once("dialog", lambda d: d.accept("Estate"))
        pg.click("#diag-new")
        pg.wait_for_function(
            "() => document.querySelector('#diag-pick').selectedOptions[0]"
            " && document.querySelector('#diag-pick').selectedOptions[0].text === 'Estate'")
        yield pg, errors, state
        b.close()


def _seed(pg):
    pg.click("#diag-seed")
    pg.wait_for_function("() => document.querySelector('#diag-seed').textContent === 'From fleet'")


def _ids(pg):
    return pg.eval_on_selector_all("#diag-svg .dshape", "e => e.map(x => x.dataset.id)")


def _labels(pg):
    return pg.eval_on_selector_all("#diag-svg .dshape", "e => e.map(x => x.textContent)")


def _pos(pg, sid):
    """The shape's position in DRAWING coordinates, not on screen.

    Seeding ends with a fit, so the zoom and pan change and every shape's
    screen rectangle moves even when nothing was touched. getBBox() is in the
    element's own user units, which is the thing these tests are actually
    asking about.
    """
    return pg.eval_on_selector(f'.dshape[data-id="{sid}"]',
                               "e => { const b = e.getBBox();"
                               " return {x: b.x, y: b.y, width: b.width, height: b.height}; }")


def _screen(pg, sid):
    """Where to put the pointer. Separate from _pos on purpose: one drives the
    mouse and must be in screen pixels, the other asserts and must be in
    drawing units. Using the drawing units to aim the mouse put the press in
    the toolbar and the drag moved nothing."""
    return pg.eval_on_selector(f'.dshape[data-id="{sid}"]',
                               "e => e.getBoundingClientRect().toJSON()")


# -------------------------------------------------------------- it draws

def test_the_fleet_becomes_shapes(canvas):
    pg, errors, _ = canvas
    _seed(pg)
    ids = _ids(pg)
    for n in FLEET["nodes"]:
        assert "fleet:" + n["label"] in ids, f"{n['label']} was not drawn: {ids}"
    assert not errors, errors


def test_each_group_gets_a_zone_around_it(canvas):
    pg, errors, _ = canvas
    _seed(pg)
    ids = _ids(pg)
    assert "fleetzone:prod" in ids
    assert "fleetzone:lab" in ids


def test_a_host_with_no_environment_falls_back_to_its_network_then_to_a_name(canvas):
    """orphan-1 has neither, so it must still land somewhere real rather than
    being dropped or grouped under an empty string."""
    pg, errors, _ = canvas
    _seed(pg)
    assert "fleetzone:Ungrouped" in _ids(pg)
    assert "fleet:orphan-1" in _ids(pg)


def test_the_controller_is_named_as_the_controller(canvas):
    pg, errors, _ = canvas
    _seed(pg)
    text = pg.eval_on_selector('.dshape[data-id="fleet:sysibleworkstation"]',
                               "e => e.textContent")
    assert "Sysible Controller" in text, text
    assert "172.16.100.135" in text, "the address a host would dial is missing"


def test_a_guest_is_joined_to_the_machine_it_runs_on(canvas):
    pg, errors, _ = canvas
    _seed(pg)
    edges = pg.eval_on_selector_all("#diag-svg .dedge", "e => e.map(x => x.dataset.id)")
    assert "fleetedge:rocky-local-1" in edges, edges


def test_a_guest_is_placed_next_to_its_hypervisor(canvas):
    """The line between them is drawn wherever the two land, so scattering them
    across the grid sends it across the zone and drops its label on somebody's
    host name -- which is how the first seeded diagram actually rendered."""
    pg, errors, _ = canvas
    _seed(pg)
    hyp = _pos(pg, "fleet:sysibleworkstation")
    guest = _pos(pg, "fleet:rocky-local-1")
    assert abs(guest["y"] - hyp["y"]) < 4, "the guest is not on its hypervisor's row"
    assert 0 < (guest["x"] - hyp["x"]) < hyp["width"] * 1.6, (
        f"the guest is not beside its hypervisor: {hyp} / {guest}")


def test_the_hypervisor_line_is_not_labelled(canvas):
    """A chip in the middle of a short edge sits on top of a box."""
    pg, errors, _ = canvas
    _seed(pg)
    assert "runs on" not in pg.inner_text("#diag-canvas")


def test_it_does_not_draw_a_line_from_every_host_to_the_controller(canvas):
    """A real relationship and a useless picture. Four hosts all pointing at one
    box hides the structure the diagram exists to show."""
    pg, errors, _ = canvas
    _seed(pg)
    edges = pg.eval_on_selector_all("#diag-svg .dedge", "e => e.length")
    assert edges == 1, f"{edges} lines drawn; only the hypervisor link belongs here"


# --------------------------------------------------------------- it syncs

def test_seeding_twice_does_not_duplicate_the_fleet(canvas):
    pg, errors, _ = canvas
    _seed(pg)
    first = sorted(_ids(pg))
    _seed(pg)
    assert sorted(_ids(pg)) == first, "the second seed added the fleet again"
    assert not errors, errors


def test_seeding_again_keeps_where_you_put_things(canvas):
    """THE POINT OF THE STABLE IDS. Rearranging a seeded diagram must not be
    work that the next seed throws away."""
    pg, errors, _ = canvas
    _seed(pg)
    sid = "fleet:sysible-server"
    before = _pos(pg, sid)
    hit = _screen(pg, sid)
    pg.mouse.move(hit["x"] + hit["width"] / 2, hit["y"] + hit["height"] / 2)
    pg.mouse.down()
    pg.mouse.move(hit["x"] + hit["width"] / 2 + 220,
                  hit["y"] + hit["height"] / 2 + 150, steps=10)
    pg.mouse.up()
    moved = _pos(pg, sid)
    assert abs(moved["x"] - before["x"]) > 60, "the drag did not take"

    _seed(pg)
    after = _pos(pg, sid)
    assert abs(after["x"] - moved["x"]) < 6 and abs(after["y"] - moved["y"]) < 6, (
        f"the seed moved it back: {moved} -> {after}")


def test_seeding_again_refreshes_a_label_that_changed_upstream(canvas):
    pg, errors, state = canvas
    _seed(pg)
    fleet = json.loads(json.dumps(FLEET))
    fleet["nodes"][1]["ip"] = "172.16.100.199"
    state["fleet"] = fleet
    _seed(pg)
    text = pg.eval_on_selector('.dshape[data-id="fleet:sysible-server"]',
                               "e => e.textContent")
    assert "172.16.100.199" in text, f"the new address did not reach the shape: {text!r}"


def test_your_own_shapes_are_never_touched(canvas):
    pg, errors, _ = canvas
    pg.click("#diag-add-note")
    mine = [i for i in _ids(pg) if not i.startswith("fleet")]
    assert len(mine) == 1
    before = _pos(pg, mine[0])

    _seed(pg)

    assert mine[0] in _ids(pg), "seeding removed a hand-drawn shape"
    after = _pos(pg, mine[0])
    assert abs(after["x"] - before["x"]) < 2 and abs(after["y"] - before["y"]) < 2, (
        f"seeding moved a hand-drawn shape: {before} -> {after}")


def test_it_says_what_it_did_and_that_nothing_is_saved_yet(canvas):
    pg, errors, _ = canvas
    pg.click("#diag-add-note")
    _seed(pg)
    msg = pg.inner_text("#msgs")
    assert "Drew 5 new hosts" in msg, (
        f"the count is wrong or counts the zones too: {msg!r}")
    assert "left your own 1 alone" in msg, msg
    assert "until you press save" in msg.lower(), (
        "an operator could close the tab believing the seed had been stored: "
        + repr(msg))


# ------------------------------------------------------- awkward answers

def test_a_guest_whose_hypervisor_is_not_visible_gets_no_dangling_line(canvas, server):
    """parents is computed across the whole fleet, but a caller may not be able
    to see both ends.

    Asserted on what is STORED, not on what is drawn. dEdgeSvg already renders
    nothing for an edge whose ends are missing, so counting elements on the
    canvas passes whether or not the rubbish was written down -- and a stored
    edge to a shape that does not exist is a line that springs into being the
    day a host with that name appears.
    """
    import urllib.request
    pg, errors, state = canvas
    fleet = json.loads(json.dumps(FLEET))
    fleet["parents"]["rocky-local-1"] = "a-hypervisor-you-cannot-see"
    state["fleet"] = fleet
    _seed(pg)
    pg.click("#diag-save")
    pg.wait_for_function("() => document.querySelector('#diag-save').textContent === 'Saved'")

    listing = json.loads(urllib.request.urlopen(server + "/api/diagrams").read())["diagrams"]
    one = json.loads(urllib.request.urlopen(
        server + "/api/diagrams/" + str(listing[0]["id"])).read())["diagram"]
    assert one["doc"]["edges"] == [], (
        "an edge to a shape that is not on the canvas was stored: %r"
        % (one["doc"]["edges"],))
    assert not errors, errors


def test_an_empty_fleet_says_so_rather_than_drawing_nothing_silently(canvas):
    pg, errors, state = canvas
    state["fleet"] = {"nodes": [], "parents": {}, "errors": [], "notes": []}
    _seed(pg)
    assert "no hosts" in pg.inner_text("#msgs").lower()
    assert _ids(pg) == [], "something was drawn from an empty fleet"


def test_a_partial_fleet_reading_is_said_out_loud(canvas):
    """The map degrades rather than blanking when an upstream is unwell, so a
    diagram drawn from half the fleet looks exactly like a complete one."""
    pg, errors, state = canvas
    fleet = json.loads(json.dumps(FLEET))
    fleet["notes"] = ["fleet-health did not answer in time."]
    state["fleet"] = fleet
    _seed(pg)
    msg = pg.inner_text("#msgs")
    assert "incomplete" in msg.lower(), msg
    assert "fleet-health" in msg, msg


def test_seeding_marks_the_diagram_unsaved(canvas):
    pg, errors, _ = canvas
    _seed(pg)
    assert pg.inner_text("#diag-save").strip().startswith("Save"), (
        "the diagram was changed but the Save button does not say so")


def test_what_was_seeded_can_be_saved_and_comes_back(canvas, server):
    import urllib.request
    pg, errors, _ = canvas
    _seed(pg)
    pg.click("#diag-save")
    pg.wait_for_function("() => document.querySelector('#diag-save').textContent === 'Saved'")

    listing = json.loads(urllib.request.urlopen(server + "/api/diagrams").read())["diagrams"]
    one = json.loads(urllib.request.urlopen(
        server + "/api/diagrams/" + str(listing[0]["id"])).read())["diagram"]
    ids = {s["id"] for s in one["doc"]["shapes"]}
    assert "fleet:sysible-server" in ids, ids
    assert one["doc"]["edges"], "the hypervisor link was not stored"
