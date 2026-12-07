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
        "import { parseTerraform, parseAnsible } from %s\n"
        "import { runGrid } from %s\n"
        "const inp = JSON.parse(process.argv[2])\n"
        "const stages = inp.map((s) => ({ engine: s.engine, status: s.status,\n"
        "  model: s.log !== undefined ? parseTerraform(s.log)\n"
        "       : s.ansible !== undefined ? parseAnsible(s.ansible) : s.model }))\n"
        "const g = runGrid(stages)\n"
        "process.stdout.write(JSON.stringify({\n"
        "  cols: g.cols.map((c) => c.label),\n"
        "  rows: g.rows.map((r) => ({ name: r.name, shared: r.shared,\n"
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

# REAL ansible output. The first version of the test below hand-built a model
# with `hostTasks` set and `hosts` empty -- and namesOf() reads `hosts`, so it
# produced NO host names, no row was ever created for one, and the merge it
# claimed to check was never exercised. It passed while the shipped graphic drew
# every machine twice. Parsed output cannot be wrong about its own shape.
ANSIBLE_LOG = """PLAY [Configure the lab] *******************************************************

TASK [Gathering Facts] *********************************************************
ok: [rocky-lab-1]
ok: [rocky-lab-2]

TASK [Ping the host] ***********************************************************
ok: [rocky-lab-1]
ok: [rocky-lab-2]

PLAY RECAP *********************************************************************
rocky-lab-1                : ok=2    changed=0    unreachable=0    failed=0
rocky-lab-2                : ok=2    changed=0    unreachable=0    failed=0
"""


def test_ansible_hosts_land_on_the_machine_terraform_built():
    """THE SECOND REPORT: "now it's doing 20 machines".

    Eight machines drawn twice -- once from the build, once from the play that
    configured them -- because machines were keyed by identity and hosts by
    name, two namespaces that could never meet.
    """
    g = _grid([
        {"engine": "terraform", "status": "success", "log": APPLY},
        {"engine": "ansible", "status": "success", "ansible": ANSIBLE_LOG},
    ])
    for host in ("rocky-lab-1", "rocky-lab-2"):
        assert _names(g).count(host) == 1, (
            f"{host} is drawn twice: once as the machine Terraform built and "
            f"once as the host Ansible configured. {_names(g)}")
    # And the Ansible column really is on that one row, not on a second one.
    assert _cell(g, "rocky-lab-1", "Ping the host")["status"] == "ok"
    # The machine columns are on the SAME row. "notrun" rather than "planned"
    # because that Terraform step has ENDED and the domain never completed --
    # the rule that stops a finished step saying "not yet". Asserting "planned"
    # here was my mistake, not the code's.
    assert _cell(g, "rocky-lab-1", "machine")["status"] == "notrun"
    assert _cell(g, "rocky-lab-1", "cloud-init")["status"] == "notrun"


def test_a_host_ansible_knows_but_terraform_never_built_still_gets_a_row():
    """The merge must not swallow hosts that have no machine of their own."""
    g = _grid([
        {"engine": "terraform", "status": "success", "log": APPLY},
        {"engine": "ansible", "status": "success",
         "ansible": ANSIBLE_LOG.replace("rocky-lab-1", "bare-metal-7")},
    ])
    assert "bare-metal-7" in _names(g), _names(g)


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


# ------------------------------------------------- a disk image is not a machine

def test_the_row_says_whether_it_is_a_machine():
    """The header counts machines, and the NAME cannot tell it which is which.

    Giving shared infrastructure rows of its own made the header count rows, so
    eight machines and four qcow2 files read as "12 machine(s)". The row has to
    carry what it is.
    """
    g = _grid([{"engine": "terraform", "status": "running", "log": APPLY}])
    by = {r["name"]: r for r in g["rows"]}
    assert by["rocky-lab-1"]["shared"] is False
    assert by["rocky-lab-base.qcow2"]["shared"] is True
    machines = [r for r in g["rows"] if not r["shared"]]
    assert sorted(r["name"] for r in machines) == [
        "rocky-lab-1", "rocky-lab-2", "suse-lab-1", "suse-lab-2"], machines
    assert len([r for r in g["rows"] if r["shared"]]) == 2


def test_a_host_ansible_knows_is_counted_as_a_machine():
    """Not everything non-shared is a Terraform machine, and that is fine."""
    g = _grid([
        {"engine": "terraform", "status": "success", "log": APPLY},
        {"engine": "ansible", "status": "success",
         "ansible": ANSIBLE_LOG.replace("rocky-lab-1", "bare-metal-7")},
    ])
    by = {r["name"]: r for r in g["rows"]}
    assert by["bare-metal-7"]["shared"] is False
