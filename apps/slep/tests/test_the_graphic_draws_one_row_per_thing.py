"""The run graphic invented machines and hid the one that was holding it up.

TWO REPORTS, one cause: the rows were built from whatever string a step
happened to know, not from the resources themselves.

1. "Went to run the original pipeline and 12 VMs are being provisioned not 8"

   Eight machines, twelve rows. Four of them were named after cloud-init ISOs:
   rocky-lab-1-ci.iso, rocky-lab-2-ci.iso, ubuntu-lab-1-ci.iso,
   ubuntu-lab-2-ci.iso. machinesOf() named a machine after ANY component that
   had a name when the domain resource had none, and a cloud-init disk's name
   is a filename. Rocky and ubuntu were exactly the groups whose VMs had never
   been built, so the destroy step had only their ISOs to work with and
   labelled them accordingly; the apply step knew them as rocky-lab-1. The
   fleet dedupes by label, so each one became two rows.

2. "This isn't being reflected" — the step panel listing SHARED INFRASTRUCTURE
   with base_rocky_lab still building, beside a graphic with no sign of it.

   A base image is a resource with its own lifecycle and it is routinely the
   slowest thing in a run. It has no [N], so it is not a machine and had no row
   and no column. A build standing still for ten minutes on an image that is
   downloading looked like a build standing still for no reason.

Rows are reconciled on IDENTITY now -- a machine is its group and index, a
shared resource is its address -- and labels are only what gets drawn.

Run: pytest tests/test_the_graphic_draws_one_row_per_thing.py
"""
import json

import pytest

from jsxrender import AVAILABLE, SKIP_REASON, render_jsx, src

pytestmark = pytest.mark.skipif(not AVAILABLE, reason=SKIP_REASON)

_TMP = [None]


@pytest.fixture(autouse=True)
def _tmp(tmp_path):
    _TMP[0] = tmp_path


def _plan(kind, res, name):
    return ['  # %s.%s will be created' % (kind, res),
            '  + resource "%s" "%s" {' % (kind, res),
            '      + name = "%s"' % name, '    }']


def _group(slug, pretty, n=2):
    out = _plan("libvirt_volume", "base_" + slug, pretty + "-base.qcow2")
    for i in range(n):
        out += _plan("libvirt_cloudinit_disk", "ci_%s[%d]" % (slug, i),
                     "%s-%d-ci.iso" % (pretty, i + 1))
        out += _plan("libvirt_volume", "disk_%s[%d]" % (slug, i),
                     "%s-%d.qcow2" % (pretty, i + 1))
        out += _plan("libvirt_domain", "vm_%s[%d]" % (slug, i),
                     "%s-%d" % (pretty, i + 1))
    return out


# Run #146 mid-flight: suse's base image is in, rocky's is still downloading.
APPLY = "\n".join(
    _group("rocky_lab", "rocky-lab") + _group("suse_lab", "suse-lab") + [
        "libvirt_volume.base_suse_lab: Creation complete after 1m15s [id=x]",
        "libvirt_volume.base_rocky_lab: Still creating... [5m40s elapsed]",
        "libvirt_cloudinit_disk.ci_rocky_lab[0]: Still creating... [5m40s elapsed]",
    ])

# The destroy that ran before it. Rocky's VMs never existed (their base image
# timed out in an earlier run), so only their ISOs were there to remove.
DESTROY = "\n".join(
    [l for i in (0, 1)
     for l in _plan("libvirt_cloudinit_disk", "ci_rocky_lab[%d]" % i,
                    "rocky-lab-%d-ci.iso" % (i + 1))]
    + ["libvirt_cloudinit_disk.ci_rocky_lab[%d]: Destruction complete after 0s" % i
       for i in (0, 1)])


def _grid(stages):
    out, err = render_jsx(
        "import { parseTerraform } from %s\n"
        "import { runGrid } from %s\n"
        "const inp = JSON.parse(process.argv[2])\n"
        "const stages = inp.map((s) => ({ engine: s.engine, status: s.status,\n"
        "  model: s.log === undefined ? s.model : parseTerraform(s.log) }))\n"
        "const g = runGrid(stages)\n"
        "process.stdout.write(JSON.stringify({\n"
        "  cols: g.cols.map((c) => c.label),\n"
        "  rows: g.rows.map((r) => ({ name: r.name,\n"
        "    cells: r.cells.map((c) => ({ word: c.word, status: c.status,\n"
        "                                 detail: c.detail })) })) }))\n"
        % (src("runParse.js"), src("fleet.js")),
        _TMP[0], argv=(json.dumps(stages),))
    assert err is None, f"runGrid threw:\n{err}"
    return json.loads(out)


def _names(g):
    return [r["name"] for r in g["rows"]]


def _cell(g, row, col):
    i = g["cols"].index(col)
    return next(r for r in g["rows"] if r["name"] == row)["cells"][i]


# ------------------------------------------------- the base image is on screen

def test_a_base_image_still_downloading_has_its_own_row():
    """The thing the run was actually waiting for, finally drawn."""
    g = _grid([{"engine": "terraform", "status": "running", "log": APPLY}])
    assert "rocky-lab-base.qcow2" in _names(g), (
        "the base image the whole build is waiting on is still invisible")
    c = _cell(g, "rocky-lab-base.qcow2", "disk")
    assert c["status"] == "in-progress" and c["word"] == "building", c
    assert "5m40s" in c["detail"], (
        f"it does not say how long it has been going: {c['detail']}")


def test_a_base_image_that_is_done_says_so():
    g = _grid([{"engine": "terraform", "status": "running", "log": APPLY}])
    assert _cell(g, "suse-lab-base.qcow2", "disk")["word"] == "created"


def test_a_shared_resource_is_hollow_where_it_does_not_belong():
    """It has no cloud-init and no domain, and must not imply it is pending."""
    g = _grid([{"engine": "terraform", "status": "running", "log": APPLY}])
    for col in ("cloud-init", "machine"):
        c = _cell(g, "rocky-lab-base.qcow2", col)
        assert c["status"] == "absent", (col, c)
        assert "shared infrastructure" in c["detail"], c["detail"]


# --------------------------------------------------- one machine, one row

def test_eight_machines_draw_eight_rows():
    """THE REPORT. Two steps, one of which knows a group only by its ISOs."""
    g = _grid([{"engine": "terraform", "status": "success", "log": DESTROY},
               {"engine": "terraform", "status": "failed", "log": APPLY}])
    machines = [n for n in _names(g) if not n.endswith("base.qcow2")]
    assert machines == ["rocky-lab-1", "rocky-lab-2",
                        "suse-lab-1", "suse-lab-2"], machines


def test_no_row_is_ever_named_after_an_iso():
    g = _grid([{"engine": "terraform", "status": "success", "log": DESTROY},
               {"engine": "terraform", "status": "failed", "log": APPLY}])
    assert not [n for n in _names(g) if n.endswith("-ci.iso")], (
        "a cloud-init ISO is being drawn as though it were a machine")


def test_the_real_name_wins_even_when_only_one_step_knows_it():
    """Order must not decide it: the domain's name wins from either side.

    The Ansible columns match hosts by this name, so a row left under a
    derived label would stop lining up with the play that configures it.
    """
    for stages in ([DESTROY, APPLY], [APPLY, DESTROY]):
        g = _grid([{"engine": "terraform", "status": "success", "log": l}
                   for l in stages])
        assert "rocky-lab-1" in _names(g), stages.index(APPLY)


def test_a_machine_with_no_name_anywhere_still_gets_one_stable_row():
    """Hand-written terraform need not name its domains."""
    log = "\n".join([
        "libvirt_domain.vm_web[0]: Creating...",
        "libvirt_cloudinit_disk.ci_web[0]: Creation complete after 1s [id=x]"])
    g = _grid([{"engine": "terraform", "status": "running", "log": log},
               {"engine": "terraform", "status": "running", "log": log}])
    assert len(g["rows"]) == 1, _names(g)
    assert not g["rows"][0]["name"].endswith(".iso")


# --------------------------------------------------------- no regressions

def test_ansible_hosts_still_line_up_with_their_machines():
    """A terraform row and the Ansible play's host are the same row."""
    g = _grid([
        {"engine": "terraform", "status": "success", "log": APPLY},
        {"engine": "ansible", "status": "success",
         "model": {"engine": "ansible", "tasks": 1, "taskList": [{"name": "Ping"}],
                   "hostTasks": {"rocky-lab-1": ["ok"]}, "recap": {"rocky-lab-1": {}}}},
    ])
    assert _names(g).count("rocky-lab-1") == 1, _names(g)
    assert _cell(g, "rocky-lab-1", "Ping")["status"] == "ok"


def test_a_shared_resource_of_its_own_kind_still_gets_a_column():
    """A network is shared infrastructure that no machine has a component of.

    The columns are built from the component kinds present, and that used to
    mean MACHINE components only — so a row would appear for the network with
    no column to sit in, and draw "none" across the whole line. Every other
    test here uses base images, and machines have disks, so the column was
    already there and this line could be deleted with them all still green.
    """
    log = "\n".join(
        _plan("libvirt_network", "homelab", "homelab")
        + _plan("libvirt_domain", "vm_web[0]", "web-1")
        + ["libvirt_network.homelab: Still creating... [12s elapsed]"])
    g = _grid([{"engine": "terraform", "status": "running", "log": log}])
    assert "network" in g["cols"], (
        f"the network has a row but no column to say anything in: {g['cols']}")
    c = _cell(g, "homelab", "network")
    assert c["status"] == "in-progress" and c["word"] == "building", c
    # And the machine honestly has no network component of its own.
    assert _cell(g, "web-1", "network")["status"] == "absent"
