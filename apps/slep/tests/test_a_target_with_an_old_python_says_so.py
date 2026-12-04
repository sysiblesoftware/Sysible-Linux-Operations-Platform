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
