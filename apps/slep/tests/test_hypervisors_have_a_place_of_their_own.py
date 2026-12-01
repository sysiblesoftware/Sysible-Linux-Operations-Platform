"""Hypervisors were reachable only from inside a per-project wizard.

REPORTED, in as many words: "I don't see a hypervisor option on SLEP."

They were right. Managing a KVM host meant: open Infrastructure, create or edit
a project, choose the libvirt provider, then choose "Remote KVM host over SSH"
-- and only on that last branch did the buttons that install libvirt, repair the
storage permissions and explain a VM that never got an address appear. Nothing
in the rail said hypervisors existed, and every project re-typed the same host,
user and URI by hand.

A hypervisor is a HOST, not a property of one project. So it lives in the rail
beside Jump Hosts and Controllers, which are the same kind of thing: something
out on the network that SLEP reaches into.

One property is load-bearing and easy to lose later: NO SSH PASSWORD IS SAVED.
The managed key is the way in, and a password is typed at the moment it is
needed. A saved hypervisor is a convenience for typing, not a credential store
for operator-chosen hosts.
"""
import re
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
SRC = HERE / "webgui" / "frontend" / "src"
VIEW = SRC / "views" / "Hypervisors.jsx"
APP = SRC / "App.jsx"


@pytest.fixture(scope="module")
def view():
    return VIEW.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def app():
    return APP.read_text(encoding="utf-8")


# ------------------------------------------------------------ it is reachable

def test_the_rail_has_a_hypervisors_entry(app):
    """The whole report was that nothing named them."""
    assert re.search(r"\{\s*key:\s*'hypervisors'", app), "no rail entry"
    assert "label: 'Hypervisors'" in app


def test_it_sits_under_reach_with_the_other_remote_things(app):
    """Grouping is the difference between "a menu item exists" and "I would have
    looked there". Controllers, Credentials and Jump Hosts are all things SLEP
    reaches into; a hypervisor is another."""
    keys = re.findall(r"\{\s*key:\s*'(\w+)'.*?\}", app, re.S)
    assert "hypervisors" in keys, keys
    assert "jumphosts" in keys
    assert abs(keys.index("hypervisors") - keys.index("jumphosts")) == 1, (
        "Hypervisors is not next to Jump Hosts: %s" % keys)
    # and nothing between them re-opens a group heading
    between = app[app.index("key: 'jumphosts'"):app.index("key: 'hypervisors'")]
    assert "group:" not in between, between


def test_the_view_is_imported_and_routed(app):
    """A rail entry with no route renders an empty pane."""
    assert "import Hypervisors from './views/Hypervisors.jsx'" in app
    assert "view === 'hypervisors' ? <Hypervisors />" in app


def test_its_icon_exists(app):
    """NavIcon renders ICONS[name]; a missing key is a silently blank square."""
    assert re.search(r"^\s*hypervisor:\s*<", app, re.M), "no 'hypervisor' icon"


def test_the_icon_avoids_the_font_block_that_drew_as_tofu(app):
    """Same rule as every other glyph here: nothing from Miscellaneous Technical."""
    line = next(l for l in app.splitlines() if re.match(r"\s*hypervisor:\s*<", l))
    assert not any(0x2300 <= ord(c) <= 0x23FF for c in line), line


# ------------------------------------------------- it does the host-level jobs

@pytest.mark.parametrize("route", [
    "infra/hypervisor-provision",
    "infra/hypervisor-permissions",
    "infra/hypervisor-why-no-ip",
    "infra/hypervisor-fix-permissions",
])
def test_every_host_action_is_offered_here(view, route):
    """The point of the page. If an action still only exists inside the project
    wizard, the operator still has to go and find it there."""
    assert route in view, route


def test_the_actions_name_the_saved_hypervisor_instead_of_retyping_it(view):
    """The whole reason to save one. hypervisor_id is resolved server-side, which
    is also what applies the organization guard to it."""
    assert "hypervisor_id: hv.id" in view, (
        "the actions do not pass the saved hypervisor, so the host must be typed again")


def test_changing_a_host_needs_more_than_reading_it(view):
    """Reporting what is wrong is for anyone who can see the page; installing
    packages and changing file ownership on someone's host is not."""
    assert "canWrite()" in view
    m = re.search(r"ACTIONS\.filter\(\(a\) => ([^)]+)\)", view)
    assert m, "the action list is not filtered by write access"


def test_the_destructive_action_is_marked_as_such(view):
    """Three of the four change nothing. Exactly one does, and it is the one
    gated on write access."""
    rows = re.findall(r"\['infra/hypervisor-[\w-]+', '[^']*', (true|false),", view)
    assert rows.count("true") == 1, rows
    assert rows.count("false") == 3, rows


# ----------------------------------------------------------- the safety rules


def _button(form, label):
    """The whole <button ...> element whose text is `label`.

    Found by locating the label and scanning BACK to the nearest "<button" --
    not by taking N characters before it. A fixed window has broken these tests
    twice already: once at +400 chars when two lines were added, and once at
    -2600 when the handler grew."""
    i = form.index(label)
    start = form.rindex("<button", 0, i)
    return form[start:i + len(label)]


def test_no_password_is_ever_saved(view):
    """A saved hypervisor must not become a store of SSH passwords to hosts an
    operator chose. The password is used for one call and never persisted."""
    form = view[view.index("function HypervisorForm"):view.index("const ACTIONS")]
    assert "password" not in form.lower() or "No password is stored" in form, form[:400]
    # The save payload, wherever the save lives. Anchored on the payload itself
    # rather than on the shape of the call after it: the POST/PATCH decision moved
    # from `hv` to `savedId` when a second click stopped re-adding the host.
    saved = form[form.index("const body = {"):]
    saved = saved[:saved.index("setSaving('saving')")]
    assert "password" not in saved, "the save payload carries a password: " + saved


def test_the_form_refuses_to_assemble_a_uri_with_no_host(view):
    """qemu+ssh://user@/system is unparseable; libvirt falls back to its default
    and the operator gets "connect to host localhost port 22: Connection refused",
    which names neither the real problem nor the empty field."""
    assert "host.trim() ?" in view, "the URI is assembled without checking the host"
    # Anchored on the SAVE button by its label. Its className is conditional now
    # (ghost once the host is saved), so matching className="primary sm" finds
    # Prepare instead -- which legitimately has no URI guard, because it cannot be
    # reached until a save has already happened.
    form = view[view.index("function HypervisorForm"):view.index("const ACTIONS")]
    save = _button(form, "'Save changes'")
    cond = re.findall(r"disabled=\{([^}]*)\}", save)
    assert cond, "Save has no disabled condition at all"
    assert "!uri" in cond[-1], (
        "Save is not disabled when no URI could be assembled: %r" % cond[-1])


def test_forgetting_one_says_what_it_does_not_do(view):
    """"Delete" next to a hypervisor reads as "destroy my VMs". It removes a row
    here and nothing else, and a project keeps working because its URI lives in
    its own variables.tf."""
    assert "Forget" in view
    assert "Nothing on the host is touched" in view


def test_the_placeholder_is_an_example_not_a_value(view):
    """A bare dotted-quad reads as a real address because of its shape. Caught by
    the existing guard when this file was written; pinned here so the next edit
    does not put one back."""
    for ph in re.findall(r'placeholder="([^"]*)"', view):
        assert not re.fullmatch(r"\s*\d{1,3}(\.\d{1,3}){3}\s*", ph), ph


# ------------------------------------------------------------ the backend half

def test_the_backend_serves_what_the_view_calls():
    from backend import app as backend_app
    paths = {getattr(r, "path", "") for r in backend_app.app.routes}
    for route in ("/hypervisors", "/hypervisors/{hid}"):
        assert route in paths, "%s is called from the view but not served" % route


def test_saving_and_changing_one_needs_an_operator():
    import inspect
    from backend import app as backend_app
    src = inspect.getsource(backend_app)
    for fn in ("def hypervisors_create", "def hypervisors_update", "def hypervisors_delete"):
        sig = src[src.index(fn):src.index(fn) + 300]
        assert "require_operator" in sig, "%s is not operator-guarded" % fn
    listing = src[src.index("def hypervisors_list"):src.index("def hypervisors_list") + 300]
    assert "current_user" in listing, "reading the list should not need an operator"


def test_one_organizations_hypervisor_cannot_be_driven_by_another():
    """hypervisor_id is resolved server-side precisely so the org guard applies.
    Trusting the id would let a saved host be borrowed across organizations."""
    import inspect
    from backend import app as backend_app
    src = inspect.getsource(backend_app)
    body = src[src.index("def _hypervisor_ssh_target"):]
    body = body[:body.index("\ndef ")]
    assert "hypervisor_id" in body, "the shared validator does not resolve a saved hypervisor"
    assert "_guard_object_org" in body, "a saved hypervisor is used without an org check"


# ---------------------------------------------- preparing while adding a host

def test_adding_a_host_can_prepare_it(view):
    """Reported: "the menu was supposed to also be able to 'prepare' the
    hypervisors with all needed software and create the network/domain etc".

    Everything needed already existed. /infra/hypervisor-provision installs
    qemu-kvm, libvirt and virtinst for the host's own package family, starts the
    daemon, adds the SSH account to the libvirt group, and defines, builds and
    autostarts the default storage pool and network.

    What did not exist was any way to reach it while ADDING a host: the button
    lived in the Manage dialog, which only opens once the host is in the list. So
    adding a brand-new KVM box recorded a connection to something that was not a
    hypervisor yet and said nothing about it."""
    form = view[view.index("function HypervisorForm"):view.index("const ACTIONS")]
    assert "infra/hypervisor-provision" in form, \
        "the Add form cannot prepare a host — preparing is still Manage-only"
    assert "Prepare this host now" in form


def test_the_record_survives_a_failed_prepare(view):
    """Adding and preparing are two operations and the second is long and remote.
    A host that was added but not prepared is a real state worth keeping, so a
    failed prepare must not look like a failed add or discard the record.

    This is now structural rather than a matter of ordering inside one handler:
    they are two buttons, and Prepare cannot run until a save has produced an id."""
    form = view[view.index("function HypervisorForm"):view.index("const ACTIONS")]
    prep = _button(form, "'Prepare host'")
    assert "infra/hypervisor-provision" in prep, "the Prepare button does not provision"
    assert "api('hypervisors'" not in prep.split("infra/hypervisor-provision")[0][-900:], \
        "the Prepare button also creates the host, which is what made a failed " \
        "prepare read as a failed add"
    assert "catch" in prep, \
        "a failed prepare is not caught, so it surfaces as though the add failed"
    assert "setPrepRes({ ok: false" in prep, \
        "the failure is swallowed rather than shown as a failed prepare"


def test_a_second_save_updates_instead_of_adding_another_host(view):
    """The dialog stays open after a prepare so the step list can be read. The
    POST/PATCH decision used to look at `hv` alone, which is null for an Add -- so
    every further click added another record: "it's registering the hypervisor
    every time I click Save + prepare"."""
    form = view[view.index("function HypervisorForm"):view.index("const ACTIONS")]
    assert "savedId" in form, "nothing remembers the record this dialog created"
    assert "if (savedId) await api('hypervisors/' + savedId" in form, (
        "the save still decides POST vs PATCH without consulting what it just "
        "created, so a second click adds a duplicate host"
    )
    assert "setSavedId(created.id)" in form, \
        "the id of the created host is never remembered"


def test_preparing_is_refused_until_the_host_is_saved(view):
    """Preparing acts on a hypervisor_id. With no record there is nothing to
    prepare, and the button says so rather than failing in the backend."""
    form = view[view.index("function HypervisorForm"):view.index("const ACTIONS")]
    prep = _button(form, "'Prepare host'")
    cond = re.findall(r"disabled=\{([^}]*)\}", prep)
    assert cond, "Prepare has no disabled condition"
    assert "!savedId" in cond[0], (
        "Prepare is not disabled before the host is saved: %r" % cond[0])
    assert "!prepPw.trim()" in cond[0], \
        "Prepare is offered with no password, which cannot install anything"


def test_the_result_of_preparing_is_shown_rather_than_dismissed(view):
    """Which step installed what, and which one stopped, is the whole value of a
    step-by-step provisioner. Closing the dialog on save would throw it away."""
    assert "keepOpen" in view, \
        "the dialog closes as soon as the record is written, so no step output is readable"
    form = view[view.index("function HypervisorForm"):view.index("const ACTIONS")]
    assert "prepRes" in form and "st.status === 'failed'" in form


def test_preparing_is_only_offered_where_it_can_work(view):
    """It runs over SSH, so it needs a remote host. Offering it for
    qemu:///system would be a checkbox whose every outcome is an error."""
    form = view[view.index("function HypervisorForm"):view.index("const ACTIONS")]
    assert "!hv && mode === 'remote'" in form, \
        "preparing is offered when editing, or for the local host, where it cannot run"


def test_a_viewer_is_told_why_there_is_no_add_button(view):
    """Reported as "I don't see the 'create' function for creating hypervisors".

    The button is behind canWrite(); the empty state said "Add one" regardless,
    so a read-only session was instructed to use a control that was not on the
    page and nothing said why. A role check that fails quietly reads as a missing
    feature."""
    empty = view[view.index("rows.length === 0"):view.index("<table>")]
    assert "cannot add one" in empty, \
        "the empty state still tells every reader to add one, button or not"
    assert "getRole()" in empty, \
        "it does not say which role the session actually has, so there is nothing to act on"


# --------------------------------------- choosing what the host actually has

def test_the_network_and_pool_can_be_chosen_not_just_typed(view):
    """Reported, with a screenshot of the Add dialog: "I can't select network or
    storage without the creation function".

    /infra/hypervisor-networks already returned {networks, pools}, each entry
    {name, active}, and its own docstring says it exists "so the wizard can offer
    what ACTUALLY exists as dropdowns". Only the project wizard ever called it.
    This form asked for free text, so the two commonest apply blockers -- naming a
    network the host calls something else, and naming one that is defined but
    inactive -- were as easy to create here as they ever were."""
    form = view[view.index("function HypervisorForm"):view.index("const ACTIONS")]
    assert "infra/hypervisor-networks" in form, \
        "the Add form still never asks the host what it has"
    assert "<select value={network}" in form and "<select value={pool}" in form, \
        "the answers are fetched but never offered as a choice"


def test_an_inactive_network_is_labelled_rather_than_silently_offered(view):
    """A defined-but-inactive network is the failure that looks like a typo: the
    name is right and the apply still fails."""
    form = view[view.index("function HypervisorForm"):view.index("const ACTIONS")]
    assert "(inactive)" in form, "an inactive network is offered as though it were usable"


def test_typing_the_name_still_works_when_the_host_cannot_be_asked(view):
    """virsh may not be installed on the SLEP host, and a host that has not been
    prepared yet has nothing to list. Replacing the field with an empty dropdown
    would make this form unusable in exactly the case it is most needed."""
    form = view[view.index("function HypervisorForm"):view.index("const ACTIONS")]
    assert "nets.length ?" in form and "pools.length ?" in form, \
        "the text inputs were replaced outright rather than kept as the fallback"


def test_the_port_cannot_be_a_word(view):
    """Seen in a real Add dialog: "sysible" in Port, assembling
    qemu+ssh://sysible@sysibleserver:sysible/system -- which libvirt cannot parse.
    Worse, the SAVED record took Number(port) || 22, so the stored port and the
    stored URI disagreed about the same host."""
    form = view[view.index("function HypervisorForm"):view.index("const ACTIONS")]
    assert re.search(r"setPort\(e\.target\.value\.replace\(/\[\^0-9\]/g", form), \
        "the Port field still accepts anything that can be typed"


def test_preparing_comes_before_listing(view):
    """Reported, with a screenshot of the dialog and the error it produced:
    "You have to prepare the host before you can list the network and storage.
    Why would this button make any sense".

    It did not. The listing button sat ABOVE the prepare step, and the only thing
    an unprepared host can answer with is
    "failed to connect to the hypervisor ... Permission denied" -- which is what
    the screenshot showed. Preparing is what CREATES the default network and pool,
    so it has to come first."""
    form = view[view.index("function HypervisorForm"):view.index("const ACTIONS")]
    prepare = form.index("Prepare this host now")
    listing = form.index("Refresh from the host")
    assert prepare < listing, \
        "the host can still be asked for its networks before anything has made them"


def test_a_successful_prepare_fills_the_fields_itself(view):
    """Having prepared the host, the pool and network now exist. Making the
    operator go and press another button to discover what was just created is the
    same question again."""
    form = view[view.index("function HypervisorForm"):view.index("const ACTIONS")]
    assert "if (pr && pr.ok) await listNetsPools()" in form, \
        "preparing creates the pool and network and then does not read them back"


# --- the sudo password has to reach every privileged call -------------------

def _provision_sh():
    import re as _re
    src = open("backend/hypervisor.py", encoding="utf-8").read()
    m = _re.search(r"PROVISION_SH = r'''(.*?)'''", src, _re.S)
    assert m, "PROVISION_SH is not where this test expects it"
    return m.group(1)


def test_every_privileged_call_carries_the_password():
    """Reported from a real prepare, and its own step list said it:

        ok  Administrative access    sudo accepted
        X   Install KVM and libvirt   sudo: a password is required

    The script validated with `sudo -S -v`, wiped the password, then ran every
    step as `sudo -n` on the cached sudo ticket. The validate proved the password
    was right and the very next sudo refused it.

    A sudo ticket in a TTY-less, non-interactive ssh session is not something to
    build on -- its keying depends on tty_tickets, on whether a terminal exists at
    all, and on the sudo version, none of which this can check on somebody else's
    host. So the dependency is removed rather than diagnosed."""
    sh = _provision_sh()
    assert "_sudo()" in sh, "there is no helper that feeds the password to sudo"
    assert "sudo -S -p ''" in sh, "sudo is not being given the password on stdin"
    assert "SUDO='sudo -n'" not in sh, (
        "privileged steps run as `sudo -n`, which needs a cached ticket that a "
        "TTY-less ssh session may not have -- this is the reported failure"
    )
    assert "SUDO='_sudo'" in sh, "the privileged steps do not route through the helper"


def test_the_password_is_not_wiped_before_the_work_that_needs_it():
    """It used to be cleared immediately after the validate, which is exactly what
    left the later steps with nothing to authenticate with."""
    sh = _provision_sh()
    first_pkg = sh.index("apt-get install")
    wipes = [i for i, line in enumerate(sh.splitlines()) if line.strip() == "SUDOPW=''"]
    # the declaration at the top is fine; a wipe before the install is not
    before = sh[:first_pkg]
    assert before.count("\nSUDOPW=''\n") <= 1, (
        "the password is cleared before the packages are installed, so those "
        "calls have nothing to authenticate with"
    )


def test_the_password_never_reaches_argv():
    """It goes in on stdin so it is not visible in `ps` on the host."""
    sh = _provision_sh()
    assert '"$SUDOPW"' not in sh.replace("printf '%s\\n' \"$SUDOPW\"", ""), (
        "the password is interpolated somewhere other than the stdin printf"
    )
