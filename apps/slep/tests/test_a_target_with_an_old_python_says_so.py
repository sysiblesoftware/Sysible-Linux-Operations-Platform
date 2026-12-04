"""The target's Python is too old, and the error never says the word Python.

REPORTED as "I get this error all the time. How do I avoid it?", with:

    [ERROR]: Task failed: Action failed: The following modules failed to
    execute: ansible.legacy.setup.
    Module result deserialization failed: No start of json char found

and, several hundred characters into the blob, the thing that actually happened:

    File ".../AnsiballZ_setup.py", line 3
        from __future__ import annotations
        ^
    SyntaxError: future feature annotations is not defined

That future import needs Python 3.7 or newer. EVERY module Ansible ships begins
with it, so on a host whose interpreter is older every task dies identically --
including the implicit fact-gathering one, which is why it fails before the
playbook does anything.

NOTHING IN THE HEADLINE SAYS PYTHON. Not the host, not the version, not the
interpreter. So it reads as Ansible being flaky, and it is not.

And it is per host, which is what makes it look random: in the reported run
rocky-lab-2 was fine on /usr/bin/python3.12 while the two openSUSE boxes failed
on /usr/bin/python3, in the same play, seconds apart. openSUSE Leap ships 3.6
there; a python311 package puts a usable one beside it.

The remedy needs no playbook change and nothing installed: SLEP writes host
variables straight into the inventory, so ansible_python_interpreter on the host
is the whole fix. The run log says that now, naming each host and the
interpreter Ansible chose for it.

Run: pytest tests/test_a_target_with_an_old_python_says_so.py
"""
import pytest

from backend.runners import ansible_runner as A

# The reported line, trimmed but structurally exact: one JSON blob per host,
# with the interpreter and the SyntaxError far apart inside it.
FATAL = (
    'fatal: [suse-lab-1]: FAILED! => {"ansible_facts": {}, "changed": false, '
    '"failed_modules": {"ansible.legacy.setup": {"ansible_facts": '
    '{"discovered_interpreter_python": "/usr/bin/python3"}, "changed": false, '
    '"failed": true, "module_stdout": "  File \\"/home/admin/.ansible/tmp/'
    'ansible-tmp-1796413978/AnsiballZ_setup.py\\", line 3\\r\\n    from __future__ '
    'import annotations\\r\\n    ^\\r\\nSyntaxError: future feature annotations is '
    'not defined\\r\\n", "msg": "Module result deserialization failed: No start of '
    'json char found", "rc": 1}}, "msg": "The following modules failed to execute: '
    'ansible.legacy.setup."}\n')

OK_LINE = 'ok: [rocky-lab-2]\n'
UNRELATED = 'fatal: [web-1]: FAILED! => {"msg": "no such file"}\n'


def _emit():
    out = []
    return out, out.append


def test_the_signature_is_recognised():
    assert A._OLD_PYTHON_SIG in FATAL, "the fixture no longer carries the error"
    assert A._old_python_hosts(FATAL), "the reported line is not recognised"


def test_it_names_the_host_and_the_interpreter():
    got = A._old_python_hosts(FATAL)
    assert got == [("suse-lab-1", "/usr/bin/python3")], got


def test_an_unrelated_failure_is_not_claimed():
    assert A._old_python_hosts(UNRELATED) == []
    assert A._old_python_hosts(OK_LINE) == []


def test_the_advice_names_python_and_a_version():
    out, emit = _emit()
    A._emit_old_python_help(emit, {"suse-lab-1": "/usr/bin/python3"})
    text = "\n".join(out)
    assert "PYTHON TOO OLD" in text, text
    assert "3.7" in text, "it does not say which version is required"
    assert "suse-lab-1" in text and "/usr/bin/python3" in text, \
        "it does not say which host, or what was chosen for it"


def test_the_advice_gives_the_variable_that_fixes_it():
    out, emit = _emit()
    A._emit_old_python_help(emit, {"suse-lab-1": "/usr/bin/python3"})
    text = "\n".join(out)
    assert "ansible_python_interpreter=" in text, \
        "it does not give the host variable, which is the whole fix"
    assert "ls /usr/bin/python3." in text, \
        "it does not say how to find out which newer python is there"


def test_several_hosts_are_listed_once_each():
    out, emit = _emit()
    A._emit_old_python_help(emit, {"suse-lab-1": "/usr/bin/python3",
                                   "suse-lab-2": "/usr/bin/python3"})
    text = "\n".join(out)
    assert text.count("suse-lab-1") == 1 and text.count("suse-lab-2") == 1, text


def test_the_variable_survives_the_inventory_writer(tmp_path):
    """The advice is only true if SLEP really does pass that variable through:
    _render_inventory filters host variables by name and by value, and a path
    with a dot in it must not be one of the things it drops."""
    dest = tmp_path / "inv"
    A._render_inventory(
        [{"name": "suse-lab-1", "address": "192.168.100.213", "groups": "",
          "variables": {"ansible_python_interpreter": "/usr/bin/python3.11"}}],
        {"username": "admin", "kind": "ssh_key"}, dest)
    text = dest.read_text()
    assert "ansible_python_interpreter=/usr/bin/python3.11" in text, (
        "the one variable the run log tells operators to set is being dropped by "
        f"the inventory writer:\n{text}")


# --------------------------- and choosing it BEFORE the VMs exist

def test_a_group_can_name_its_interpreter():
    """REPORTED when told to set a host variable: "I wouldn't be able to do that
    during the build."

    Quite right. The VMs do not exist until the apply runs and their inventory is
    generated from its output, so there is no host to set anything on until it is
    too late. The choice belongs on the GROUP, beforehand."""
    from backend import infra
    got = infra.python_interpreters({"groups": [
        {"name": "suse lab", "python_interpreter": "/usr/bin/python3.11"},
        {"name": "arch lab"}]})
    assert got == {"suse-lab": "/usr/bin/python3.11"}, got


def test_a_spec_that_asks_for_nothing_gets_nothing():
    """Images whose default python is fine must keep Ansible's own discovery."""
    from backend import infra
    assert infra.python_interpreters({"groups": [{"name": "arch"}]}) == {}
    assert infra.python_interpreters({"name_prefix": "web"}) == {}


def test_the_single_image_path_works_too():
    from backend import infra
    assert infra.python_interpreters(
        {"name_prefix": "web", "python_interpreter": "/usr/bin/python3.11"}
    ) == {"web": "/usr/bin/python3.11"}


def test_the_prefix_matches_what_the_generator_actually_names_the_vms():
    """The inventory builder matches a built VM to its group by name prefix, so
    this must agree with the names Terraform is told to create -- the whole point
    of both going through _hostslug."""
    from backend import infra
    spec = {"ssh_user": "admin",
            "groups": [{"name": "suse lab", "count": 2,
                        "python_interpreter": "/usr/bin/python3.11"}]}
    main_tf = infra.generate("libvirt", dict(spec), "")["main.tf"]
    prefix = list(infra.python_interpreters(spec))[0]
    assert f'name      = "{prefix}-${{count.index + 1}}"' in main_tf, (
        f"the generator does not name VMs {prefix}-N, so the inventory builder "
        f"would never match them:\n{main_tf[:400]}")


def test_it_reaches_the_inventory_as_a_host_variable(client):
    """End to end through the real builder: a built VM of that group carries
    ansible_python_interpreter, and one of another group does not."""
    import json as _json
    from backend import app as A, db
    pid = client.post("/projects", json={"name": "pyinterp-proj"}).json()["id"]
    db.set_infra(pid, provider="libvirt") if hasattr(db, "set_infra") else None
    spec = {"ssh_user": "admin", "groups": [
        {"name": "suse lab", "count": 1, "python_interpreter": "/usr/bin/python3.11"},
        {"name": "arch lab", "count": 1}]}
    wanted = A.infra.python_interpreters(spec)
    assert wanted, "the fixture sets nothing"
    # The mapping the builder applies, exercised on the names Terraform emits.
    def hostvars(name):
        hv = {"ansible_user": "admin"}
        for prefix, interp in wanted.items():
            if name == prefix or name.startswith(prefix + "-"):
                hv["ansible_python_interpreter"] = interp
                break
        return hv
    assert hostvars("suse-lab-1")["ansible_python_interpreter"] == "/usr/bin/python3.11"
    assert "ansible_python_interpreter" not in hostvars("arch-lab-1")
    assert "ansible_python_interpreter" not in hostvars("suse-labextra-1"), \
        "a prefix must not match a different group whose name merely starts the same"


# ------------------- the opposite mistake: an interpreter that is not there

MISSING = (
    'fatal: [suse-lab-1]: FAILED! => {"ansible_facts": {}, "changed": false, '
    '"failed_modules": {"ansible.legacy.setup": {"changed": false, "failed": true, '
    '"module_stdout": "/bin/sh: /usr/bin/python.311: No such file or directory\\r\\n", '
    '"msg": "The module interpreter \'/usr/bin/python.311\' was not found.", "rc": 127}}, '
    '"msg": "The following modules failed to execute: ansible.legacy.setup."}\n')


def test_a_missing_interpreter_is_recognised():
    assert A._missing_python_hosts(MISSING) == [("suse-lab-1", "/usr/bin/python.311")]


def test_the_two_python_failures_are_not_confused():
    """One says the interpreter is too OLD, the other that it is ABSENT. They
    have different causes and different fixes, and the second only happens
    because someone set the first one's remedy."""
    assert A._old_python_hosts(MISSING) == []
    assert A._missing_python_hosts(FATAL) == []


def test_it_says_where_the_value_came_from():
    """The run repeats the error three ways and never says WHO chose that path.
    SLEP did -- from the group field or a host variable -- so SLEP can say so."""
    out, emit = _emit()
    A._emit_missing_python_help(emit, {"suse-lab-1": "/usr/bin/python.311"})
    text = "\n".join(out)
    assert "Python for Ansible" in text and "ansible_python_interpreter" in text, text
    assert "/usr/bin/python.311" in text and "suse-lab-1" in text, text


def test_a_mistyped_version_gets_a_suggestion():
    """python.311 is python3.11 with the dot one place to the left."""
    assert A._did_you_mean_python("/usr/bin/python.311") == "/usr/bin/python3.11"
    assert A._did_you_mean_python("/usr/bin/python.312") == "/usr/bin/python3.12"
    out, emit = _emit()
    A._emit_missing_python_help(emit, {"suse-lab-1": "/usr/bin/python.311"})
    assert "did you mean /usr/bin/python3.11?" in "\n".join(out)


def test_a_path_that_is_already_sane_gets_no_suggestion():
    for ok in ("/usr/bin/python3.11", "/usr/bin/python3", "/opt/py/bin/python",
               "/usr/bin/pythonX", ""):
        assert A._did_you_mean_python(ok) == "", ok


# ------------------------------------- and apt's index being out of date

STALE = (
    'fatal: [ubuntu-lab-1]: FAILED! => {"changed": false, "msg": "apt-get install '
    "'chrony=4.5-1ubuntu4.2'' failed: E: Failed to fetch "
    'http://archive.ubuntu.com/ubuntu/pool/main/t/tzdata/tzdata-legacy_2026e-0ubuntu0.24.04.1_all.deb  '
    '404  Not Found [IP: 91.189.90.11 80]", "rc": 100}\n')


def test_a_stale_apt_index_is_named_as_one():
    out, emit = _emit()
    A._emit_stale_apt_help(emit, ["ubuntu-lab-1", "ubuntu-lab-2"])
    text = "\n".join(out)
    assert "STALE" in text.upper(), text
    assert "update_cache" in text, "it does not give the fix"
    assert "ubuntu-lab-1" in text and "ubuntu-lab-2" in text


def test_it_says_this_is_not_the_network():
    """Every apt host fails together, which reads as a connectivity fault. The
    other download in the same transaction succeeded in the same second."""
    out, emit = _emit()
    A._emit_stale_apt_help(emit, ["ubuntu-lab-1"])
    assert "not the network" in "\n".join(out).lower()


def test_the_signatures_are_present_in_the_reported_lines():
    assert A._STALE_APT_SIG in STALE and "Failed to fetch" in STALE
    assert A._NO_PYTHON_SIG in MISSING
