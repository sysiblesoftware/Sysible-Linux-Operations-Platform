"""One graph for the whole run, in each step's own words.

REPORTED against the run visualizer, with a screenshot of the Terraform step's
machine fan-out -- four machines branching off a server icon, two building, two
planned:

    "This graph should be applied to all steps in the pipeline and be unified"

It existed for exactly as long as Terraform was the step you were looking at. The
moment the sequence moved on to building an inventory, configuring the machines
and enrolling them, the four machines vanished and each later step drew something
of its own in its own shape -- a text line, a host grid, a row list.

So the fleet is computed from the WHOLE sequence and drawn once: the nodes stay
put from the first step to the last, and what changes as you select a step is what
each node SAYS. Asked which vocabulary to use, the operator chose each step's own
-- Terraform goes on saying created/building/planned, Ansible goes on saying
ok/changed/failed/unreachable -- so the legend follows the step rather than
flattening into one neutral set that would mean slightly the wrong thing in both.

The logic is a pure module with no imports (webgui/frontend/src/fleet.js) so it
can be tested without a browser. This project has no JavaScript test runner and
adding one to test a graph is the wrong trade, so these drive it with node, over
real parser output rather than hand-built models.

Run: pytest tests/test_one_graph_for_the_whole_run.py
"""
import json
import os
import re
import shutil
import subprocess

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "webgui", "frontend", "src")
FLEET = os.path.join(SRC, "fleet.js")
PARSE = os.path.join(SRC, "runParse.js")

pytestmark = pytest.mark.skipif(shutil.which("node") is None,
                                reason="node is not installed")

# Shaped exactly like terraform's own output, because the point is to exercise the
# real parser: two machines, one mid-build with a slow volume, one not started.
# Shaped exactly like terraform's own output, because the point is to exercise the
# real parser. FOUR machines, two of them mid-build and two not started -- and the
# later steps below know only two of them. That asymmetry is load-bearing: with a
# fleet every step already knew in full, "build the fleet from the whole sequence"
# and "build it from the selected step" produce the same list, and a test over it
# proves nothing. (It did: the mutation survived.)
TF_APPLY = """
Terraform will perform the following actions:

  # libvirt_domain.vm_arch[0] will be created
  + resource "libvirt_domain" "vm_arch" {
      + name = "arch-1"
    }

  # libvirt_volume.disk_arch[0] will be created
  + resource "libvirt_volume" "disk_arch" {
      + name = "arch-1.qcow2"
    }

  # libvirt_domain.vm_rocky[0] will be created
  + resource "libvirt_domain" "vm_rocky" {
      + name = "rocky-1"
    }

  # libvirt_domain.vm_suse[0] will be created
  + resource "libvirt_domain" "vm_suse" {
      + name = "suse-1"
    }

  # libvirt_domain.vm_ubuntu[0] will be created
  + resource "libvirt_domain" "vm_ubuntu" {
      + name = "ubuntu-1"
    }

Plan: 5 to add, 0 to change, 0 to destroy.
libvirt_volume.disk_arch[0]: Creating...
libvirt_volume.disk_arch[0]: Still creating... [1m0s elapsed]
libvirt_domain.vm_rocky[0]: Creating...
libvirt_domain.vm_rocky[0]: Still creating... [1m0s elapsed]
"""

TF_DESTROY = """
  # libvirt_domain.vm_arch[0] will be destroyed
  - resource "libvirt_domain" "vm_arch" {
      - name = "arch-1"
    }
Plan: 0 to add, 0 to change, 1 to destroy.
libvirt_domain.vm_arch[0]: Destroying...
libvirt_domain.vm_arch[0]: Destruction complete after 2s
"""

# Two of Terraform's four, plus a host Terraform never made (an inventory can name
# machines this project did not create). "aaa-extra" sorts BEFORE every Terraform
# name on purpose: first-seen order has to survive, and sorting the fleet
# alphabetically would move it to the front. Without a name like that, Terraform's
# own order is already alphabetical-by-group and a sort is invisible. (It was.)
ANSIBLE = """
PLAY [all] *********************************************************************

TASK [Gathering Facts] *********************************************************
ok: [arch-1]
ok: [aaa-extra]

TASK [Install nginx] ***********************************************************
changed: [arch-1]
fatal: [rocky-1]: FAILED! => {"msg": "no package"}
"""

ENROLL = """
== SLEP run #29 · enroll VMs into Controller ==
✓ arch-1 192.168.1.10 — registered
✗ rocky-1 192.168.1.11 — agent did not come up
Enrolled 1/2 into https://controller.example.
== finished: exit code 0 ==
"""

INVENTORY_OK = 'Built inventory "infra-1" (#4) with 2 host(s).\n'


def _node(expr, setup=""):
    """Evaluate a JS expression against fleet.js + runParse.js, return its JSON."""
    code = (
        f"import * as F from {json.dumps(FLEET)};\n"
        f"import * as P from {json.dumps(PARSE)};\n"
        f"const TF_APPLY = {json.dumps(TF_APPLY)};\n"
        f"const TF_DESTROY = {json.dumps(TF_DESTROY)};\n"
        f"const ANSIBLE = {json.dumps(ANSIBLE)};\n"
        f"const ENROLL = {json.dumps(ENROLL)};\n"
        f"const INVENTORY_OK = {json.dumps(INVENTORY_OK)};\n"
        "const tf = P.parseRun('terraform', TF_APPLY);\n"
        "const tfd = P.parseRun('terraform', TF_DESTROY);\n"
        "const ans = P.parseRun('ansible', ANSIBLE);\n"
        "const enr = P.parseRun('enroll', ENROLL);\n"
        "const inv = P.parseRun('inventory', INVENTORY_OK);\n"
        "const SEQ = [{engine:'terraform', model:tf}, {engine:'inventory', model:inv},"
        " {engine:'ansible', model:ans}, {engine:'enroll', model:enr}];\n"
        f"{setup}\n"
        f"process.stdout.write(JSON.stringify({expr}));\n"
    )
    r = subprocess.run(["node", "--input-type=module", "-e", code],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


# ---- the fleet is the whole sequence, not the selected step -----------------
def test_the_fleet_is_every_machine_the_sequence_touches():
    """Terraform's four AND the one only Ansible knows -- the union, not the
    selected step's own list."""
    assert _node("F.fleetFrom(SEQ)") == ["arch-1", "rocky-1", "suse-1", "ubuntu-1", "aaa-extra"]


def test_terraforms_order_wins_not_the_alphabet():
    """The machines come out in the order the sequence met them. Sorting by name
    would reshuffle the graph between steps, which is the opposite of unified --
    and would put "aaa-extra", which only Ansible knows, above the machines
    Terraform built first."""
    got = _node("F.fleetFrom(SEQ)")
    assert got[0] == "arch-1", got
    assert got[-1] == "aaa-extra", got
    assert got != sorted(got), "the fleet came out alphabetical"


def test_a_machine_is_still_on_the_graph_while_ansible_configures_it():
    """THE REPORT. Selecting the Ansible step used to lose the fan-out entirely --
    and suse-1/ubuntu-1, which Ansible's own log never mentions, have to be on it."""
    nodes = _node("F.fleetView(SEQ, 'ansible', ans).nodes")
    assert [n["name"] for n in nodes] == ["arch-1", "rocky-1", "suse-1", "ubuntu-1", "aaa-extra"]


def test_every_step_draws_the_same_machines():
    got = _node("SEQ.map((s) => F.fleetView(SEQ, s.engine, s.model).nodes.map((n) => n.name))")
    assert got == [["arch-1", "rocky-1", "suse-1", "ubuntu-1", "aaa-extra"]] * 4, got


def test_a_host_the_play_has_not_reached_is_pending_not_missing():
    """suse-1 exists (Terraform planned it) and Ansible has said nothing about it.
    That is "pending", not absent -- dropping it is how the graph used to shrink
    as the run went on."""
    nodes = {n["name"]: n for n in _node("F.fleetView(SEQ, 'ansible', ans).nodes")}
    assert nodes["suse-1"]["status"] == "pending", nodes["suse-1"]
    assert nodes["suse-1"]["word"] == "pending"


# ---- each step keeps its own words ------------------------------------------
def test_terraform_still_says_created_and_building():
    nodes = {n["name"]: n for n in _node("F.fleetView(SEQ, 'terraform', tf).nodes")}
    assert nodes["arch-1"]["word"] == "building", nodes["arch-1"]
    assert "1m0s" in nodes["arch-1"]["detail"], nodes["arch-1"]
    assert nodes["rocky-1"]["word"] == "building", nodes["rocky-1"]
    assert nodes["suse-1"]["word"] == "planned", nodes["suse-1"]


def test_a_teardown_says_destroyed_not_created():
    n = _node("F.nodeState('terraform', tfd, 'arch-1')")
    assert n["word"] == "destroyed", n
    legend = _node("F.legendFor('terraform', tfd)")
    assert [l["label"] for l in legend][:2] == ["destroyed", "destroying"], legend


def test_ansible_still_says_ok_changed_and_failed():
    nodes = {n["name"]: n for n in _node("F.fleetView(SEQ, 'ansible', ans).nodes")}
    assert nodes["arch-1"]["word"] == "changed", nodes["arch-1"]
    assert nodes["rocky-1"]["word"] == "failed", nodes["rocky-1"]
    assert "1 ok" in nodes["arch-1"]["detail"], nodes["arch-1"]


def test_enroll_says_enrolled_and_why_it_did_not():
    nodes = {n["name"]: n for n in _node("F.fleetView(SEQ, 'enroll', enr).nodes")}
    assert nodes["arch-1"]["word"] == "enrolled", nodes["arch-1"]
    assert nodes["arch-1"]["detail"] == "192.168.1.10"
    assert nodes["rocky-1"]["word"] == "failed"
    assert "agent did not come up" in nodes["rocky-1"]["detail"]


def test_the_legend_follows_the_step():
    """The operator chose each step's own vocabulary over one neutral set, so the
    legend has to change with the step -- and must never be Ansible's words over
    Terraform's nodes."""
    tf = [l["label"] for l in _node("F.legendFor('terraform', tf)")]
    ans = [l["label"] for l in _node("F.legendFor('ansible', ans)")]
    assert tf == ["created", "building", "planned", "error"], tf
    assert "unreachable" in ans and "changed" in ans, ans
    assert tf != ans


def test_the_colours_are_the_ones_the_visualizer_already_used():
    """A unified graph that recoloured every step would read as a redesign of
    something that was not reported as wrong."""
    assert _node("F.TF_COLOR.complete") == "var(--ok,#63c869)"
    assert _node("F.HOST_COLOR.unreachable") == "#c678dd"


# ---- the pieces it is built from --------------------------------------------
def test_machines_keep_their_real_names():
    assert _node("F.machinesOf(tf).map(F.machineLabel)") == ["arch-1", "rocky-1", "suse-1", "ubuntu-1"]


def test_two_vm_groups_do_not_collapse_on_a_shared_index():
    """vm_arch[0] and vm_rocky[0] are two machines, not one."""
    assert len(_node("F.machinesOf(tf)")) == 4


def test_shared_infrastructure_is_not_a_machine():
    """A network or a base volume has no index, so it is not a node on the fleet."""
    got = _node("F.machinesOf(P.parseRun('terraform', "
                "'  # libvirt_network.net will be created\\n'))")
    assert got == [], got


def test_an_empty_sequence_is_an_empty_fleet():
    assert _node("F.fleetFrom([])") == []
    assert _node("F.fleetFrom(null)") == []


def test_a_step_with_nothing_parsed_yet_says_waiting():
    n = _node("F.nodeState('terraform', null, 'arch-1')")
    assert n["status"] == "waiting", n


# ---- wired once, and only once ----------------------------------------------
def _read(*parts):
    return open(os.path.join(SRC, *parts), encoding="utf-8").read()


def test_the_graph_is_rendered_once_for_the_whole_run():
    """ONE graph. Rendering it per stage would be the thing that was reported,
    with extra steps."""
    runs = _read("views", "Runs.jsx")
    assert runs.count("<FleetFlow") == 1, "the fleet graph is drawn more than once"
    assert "fleetView(" in runs, "Runs.jsx does not build the fleet at all"


def test_the_terraform_step_no_longer_draws_its_own_fan_out():
    """It drew the only one there was; leaving it would put two of the same
    diagram on the page the moment the shared one appeared above it."""
    viz = _read("views", "RunViz.jsx")
    # To the next TOP-LEVEL function of any kind. Slicing on "\nfunction " alone
    # ran to end-of-file, because TerraformViz is the last plain `function` and
    # FleetFlow below it is an `export function` -- so the test read FleetFlow's
    # own flow box as Terraform's and failed on the fix it was written to check.
    body = viz[viz.index("function TerraformViz("):]
    nxt = re.search(r"\n(?:export )?function ", body[1:])
    body = body[:nxt.start() + 1] if nxt else body
    assert "viz-flow-box" not in body, \
        "TerraformViz still draws a flow box of its own"


def test_the_fleet_is_built_from_every_stage_not_the_selected_one():
    """fleetFrom over the whole sequence is the difference between a graph that
    persists and the one that vanished."""
    runs = _read("views", "Runs.jsx")
    call = runs[runs.index("fleetView("):]
    call = call[:call.index("\n", call.index(")"))]
    assert "list" in call, call


def test_the_logic_stays_testable_without_a_browser():
    """fleet.js must not grow a React import: these tests drive it with node, and
    the day it imports a component they stop being able to."""
    src = _read("fleet.js")
    # An import STATEMENT, not the word: the module's own header explains that it
    # has no imports, and a substring test fails on its own documentation.
    bad = re.findall(r"^\s*import\s", src, re.M)
    assert not bad, f"fleet.js has grown an import; it has to stay pure: {bad}"
    assert "from 'react'" not in src, "fleet.js reaches for React"


def test_the_shared_graph_sizes_to_its_machines():
    """.flow-resize is a fixed 300px window, which is 170px of nothing under four
    machines -- and this is now the first thing on the pane for every step."""
    css = _read("styles.css")
    viz2 = _read("views", "RunViz.jsx")
    # BOTH graphs in the one graph area fit what they draw: the fan-out and the
    # selected step's detail. A fixed 300px window is dead space under four
    # machines and a scrollbar inside a box inside a pane under a long play.
    assert ".flow-fit{" in css, "no sizing rule for the graph boxes"
    assert viz2.count('className="flow-resize flow-fit"') == 2, \
        "a graph box is still padded out to a fixed height"


def test_the_graph_scales_down_to_the_pane():
    """Reported as "on a small screen the slep visual isn't good, I can't see
    anything": the drawing is laid out 460 wide inside a scrolling box, so a
    narrower pane showed a slice of it behind a horizontal scrollbar.

    Measured in Chromium after the change: a 320px viewport renders the svg at
    270px with no horizontal scroll, and a 900px one leaves it at 460 rather than
    blowing a 12px label up to 23px.
    """
    viz = _read("views", "RunViz.jsx")
    assert 'className="viz-flow fleet-svg"' in viz, "the fleet svg has no class to size"
    assert 'preserveAspectRatio="xMinYMid meet"' in viz, viz[:0]
    css = _read("styles.css")
    rule = css[css.index(".fleet-svg{"):css.index("}", css.index(".fleet-svg{"))]
    assert "max-width:100%" in rule, rule
    assert "height:auto" in rule, \
        "a width that shrinks while height stands still is a distorted graph"


# ---- the detail graph is at the top too, not inside a column ----------------
def test_a_stage_block_draws_no_graph():
    """Reported against the one-graph screen: "why is the smaller graphic the one
    with ALL the run steps? That should be at the top. The individual pipeline
    items don't need a graph."

    The host x task matrix is the richest picture in the console and it was
    rendering at about a third of the width of the fan-out above it, inside the
    Ansible column. AnsibleViz keeps its host cards and draws nothing.
    """
    viz = _read("views", "RunViz.jsx")
    body = viz[viz.index("function AnsibleViz("):]
    nxt = re.search(r"\n(?:export )?function ", body[1:])
    body = body[:nxt.start() + 1] if nxt else body
    assert "viz-flow-box" not in body, "AnsibleViz still draws a graph of its own"
    assert "HostReachFlow" not in body, "AnsibleViz still draws the matrix inline"
    assert "viz-grid" in body, "and it lost its host cards with it"


def test_the_detail_graph_is_rendered_beside_the_fleet():
    runs = _read("views", "Runs.jsx")
    assert runs.count("<StepDetailFlow") == 1, "the detail graph is not at the top"
    assert runs.index("<FleetFlow") < runs.index("<StepDetailFlow"), \
        "the fleet should come first; the step's detail hangs under it"


def test_only_ansible_has_a_detail_graph():
    """The enroll list and the inventory summary are content, not diagrams --
    they stay in their own blocks, and nothing is drawn twice."""
    viz = _read("views", "RunViz.jsx")
    i = viz.index("export function StepDetailFlow(")
    body = viz[i:i + 1800]
    assert "engine !== 'ansible'" in body, body[:300]
    assert "return null" in body


def test_the_zoom_moved_with_the_diagram_it_controls():
    """Leaving the control in AnsibleViz and the diagram at the top would be a
    percentage box that zooms something else."""
    viz = _read("views", "RunViz.jsx")
    i = viz.index("export function StepDetailFlow(")
    body = viz[i:i + 1800]
    assert "useState(1)" in body and "zoom-ctl" in viz[i:i + 4000], body[:300]
    ans = viz[viz.index("function AnsibleViz("):]
    nxt = re.search(r"\n(?:export )?function ", ans[1:])
    ans = ans[:nxt.start() + 1] if nxt else ans
    assert "setZoom" not in ans, "AnsibleViz still owns a zoom with nothing to zoom"


# ------------------------------------------------------------------------
# AND THEN THE TASK DOTS DISAPPEARED.
#
# Reported with a screenshot of the Enroll step selected and no per-task matrix
# anywhere on the screen: "You didn't fix this. All steps need to be in the
# graphic. It was there before."
#
# The fleet graph was correctly keyed to the SELECTION -- that is the whole
# point of the feature above, each step in its own words. The task detail under
# it was keyed to the selection too, by copying the same two props, and only
# Ansible draws one. So selecting any of the other three steps rendered nothing:
# not an empty box, not a message, nothing. The dots looked deleted.
#
# The tasks a play ran are a fact about the RUN, so detailStage() answers from
# the sequence, not from the selection.
# ------------------------------------------------------------------------
def test_the_task_detail_survives_selecting_a_step_that_has_none():
    """Enroll selected -- the exact screenshot. The Ansible stage still supplies
    the matrix."""
    got = _node("F.detailStage(SEQ, SEQ[3]).engine")
    assert got == "ansible", got
    for i, name in ((0, "terraform"), (1, "inventory"), (3, "enroll")):
        assert _node(f"F.detailStage(SEQ, SEQ[{i}]).engine") == "ansible", name


def test_selecting_the_ansible_step_still_shows_that_step():
    """It must not quietly swap in a different stage's tasks when you HAVE
    selected the one you want to look at."""
    assert _node("F.detailStage(SEQ, SEQ[2]) === SEQ[2]") is True


def test_the_latest_ansible_stage_wins():
    """Two plays in one pipeline: the matrix shows where the hosts ended up, which
    is the last one -- the same state the rest of the view is showing."""
    setup = ("const A2 = {engine:'ansible', model:{...ans, tasks:[]}};\n"
             "const TWO = [SEQ[0], SEQ[2], SEQ[1], A2, SEQ[3]];\n")
    assert _node("F.detailStage(TWO, TWO[4]) === TWO[3]", setup) is True


def test_a_run_with_no_ansible_step_draws_nothing():
    """A terraform-only run genuinely has no tasks. An empty grid would be a
    worse answer than no grid."""
    assert _node("F.detailStage([SEQ[0], SEQ[1]], SEQ[0])") is None
    assert _node("F.detailStage([], null)") is None
    assert _node("F.detailStage(null, null)") is None


def test_a_selected_ansible_step_with_nothing_parsed_yet_falls_back():
    """A stage that is still starting has no model. Keying off it would blank the
    matrix mid-run, which is exactly how this regression looked."""
    setup = ("const PENDING = {engine:'ansible', model:null};\n"
             "const MID = [SEQ[0], SEQ[2], PENDING];\n")
    assert _node("F.detailStage(MID, MID[2]) === MID[1]", setup) is True


def test_the_view_feeds_the_detail_from_the_run_not_the_selection():
    """The component must read the run-derived stage. Passing fleet.engine /
    fleet.model straight back in is the bug."""
    runs = _read("views", "Runs.jsx")
    i = runs.index("<StepDetailFlow")
    tag = runs[i:i + 240]
    assert "detailEngine" in tag and "detailModel" in tag, tag
    assert "fleet.engine" not in tag and "fleet.model" not in tag, tag
    assert "detailStage(" in runs, "the view no longer uses the shared helper"
