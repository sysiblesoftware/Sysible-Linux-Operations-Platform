"""Every host script must send the password with each sudo, not ride a ticket.

REPORTED as "slep hypervisor sudo passwords don't seem to be working", and the
step list said it exactly:

    ok  Administrative access   sudo accepted
    ok  Identify the distribution
    ok  CPU virtualisation
    X   Install KVM and libvirt  sudo: a password is required

The validate proved the password was right and the very next sudo refused it.
The pattern was `sudo -S -v` once, wipe the password, then `sudo -n` for every
call after -- which depends on a cached sudo ticket whose keying in a TTY-less
ssh session varies with tty_tickets, with whether a terminal exists at all, and
with the sudo version. Nothing here can tell which applied on somebody else's
host, so the dependency is removed rather than diagnosed.

PROVISION_SH was fixed and the SHARED PREAMBLE was not, so storage permissions,
fix permissions and why-no-IP went on failing the same way for another round.
That is what this file is really guarding: the fix has to hold in every script,
not in the one that was reported.
"""
import pytest

from backend import hypervisor as H

SCRIPTS = {
    "PROVISION_SH": H.PROVISION_SH,
    "_PREAMBLE_SH": H._PREAMBLE_SH,
    "WHY_NO_IP_SH": H.WHY_NO_IP_SH,
    "CHECK_SH": H.CHECK_SH,
}


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_no_script_relies_on_a_cached_sudo_ticket(name):
    src = SCRIPTS[name]
    assert "SUDO='sudo -n'" not in src, (
        f"{name} still sets SUDO to `sudo -n`, so every privileged step after the "
        "first depends on a ticket that a non-interactive ssh session may not keep")


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_every_script_passes_the_password_to_each_sudo(name):
    src = SCRIPTS[name]
    assert "_sudo() { printf '%s\\n' \"$SUDOPW\" | sudo -S -p '' \"$@\"; }" in src, (
        f"{name} has no _sudo helper, so it cannot be giving the password to each call")


@pytest.mark.parametrize("name", ["PROVISION_SH", "_PREAMBLE_SH", "WHY_NO_IP_SH"])
def test_the_password_is_not_wiped_before_the_work(name):
    """`SUDOPW=''` immediately after validating is the bug itself: it throws away
    the only thing the later sudo calls could have used."""
    src = SCRIPTS[name]
    head = src.split("_sudo()", 1)[0]
    assert "SUDOPW=''" in head, f"{name} never initialises SUDOPW"
    # After the helper is defined, the password must survive until the end.
    body = src.split("_sudo()", 1)[1]
    first_wipe = body.find("SUDOPW=''")
    if first_wipe != -1:
        tail = body[first_wipe:]
        assert "sudo" not in tail.replace("SUDOPW", ""), (
            f"{name} wipes SUDOPW while sudo calls still follow it")


def test_the_vm_process_probe_also_carries_the_password():
    """as_qemu's unprivileged branch ran `sudo -n -u ... -g ...` on the same
    ticket, so the storage probe failed for the same reason the steps did."""
    assert "_sudo -u \"$QU\" -g \"$QG\"" in H._QEMU_ID_SH, (
        "as_qemu still uses a ticket-dependent sudo to become the VM process")
