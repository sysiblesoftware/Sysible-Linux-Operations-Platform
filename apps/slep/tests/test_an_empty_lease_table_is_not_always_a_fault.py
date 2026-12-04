"""A bridged network has no DHCP leases, and that is not a VM fault.

REPORTED by pasting an apply that died on:

    Error: couldn't retrieve IP address of domain id: 5a6e34da-...
    1) is the domain running properly?  ... 5) if you use bridge network, the
    domain should have the pkg qemu-agent installed
    context deadline exceeded

with SLEP's own annotation underneath, which said:

    Already ruled out by this project's own Terraform:
      • no VM forces address detection through the QEMU guest agent, so the DHCP
        lease is being read the way it should be

THAT IS BACKWARDS. libvirt runs dnsmasq only for a network it ROUTES --
nat, route, isolated. For <forward mode='bridge'/> the VMs sit on the host LAN,
the LAN's own DHCP server answers them, and libvirt's lease table stays empty
FOREVER, for a completely healthy VM holding a completely good address. There,
the only way to read the address is the QEMU guest agent -- so a project that
does not ask for the agent and waits for a lease can never finish, and libvirt's
own suggestion (5) says exactly that.

So the absence of qemu_agent was not a cause eliminated. On this one kind of
network it IS the cause, and it was being printed under the word "ruled out".

Two things said the wrong thing about the same emptiness:

  * the run log, above
  * "Why did a VM get no IP?", which read a missing lease as "it booted and never
    asked for an address. Look at the guest, not the hypervisor" -- sending the
    operator to search a guest that is fine

The diagnostic now asks the host what kind of network it is (net-dumpxml, in the
session it already holds -- one more virsh in an existing connection, not another
ssh; this host bans six failed logins) and says which of the two situations this
is. The run log stops ruling the cause out and names the one command that settles
it, because whether the network is bridged is a fact about the HOST that the
Terraform cannot see.

Run: pytest tests/test_an_empty_lease_table_is_not_always_a_fault.py
"""
import os
import re

import pytest

from backend import hypervisor
from backend.runners import terraform_runner as T


# ---------------------------------------------------------------- the run log

def _project(tmp_path, monkeypatch, main_tf, variables_tf=""):
    (tmp_path / "main.tf").write_text(main_tf)
    if variables_tf:
        (tmp_path / "variables.tf").write_text(variables_tf)
    monkeypatch.setattr(T.db, "project_dir", lambda pid: tmp_path)
    return 1


NAT_WAIT = """
resource "libvirt_domain" "vm" {
  cpu { mode = "host-passthrough" }
  network_interface {
    network_name   = var.network
    wait_for_lease = true
  }
}
"""

BRIDGE_AGENT = """
resource "libvirt_domain" "vm" {
  cpu { mode = "host-passthrough" }
  qemu_agent = true  # sysible:net_mode=bridge
  network_interface {
    network_name   = var.network
    wait_for_lease = true
  }
}
"""

VARS = 'variable "network" {\n  type    = string\n  default = "homelab"\n}\n'


def test_the_missing_agent_is_no_longer_called_a_rule_out(tmp_path, monkeypatch):
    pid = _project(tmp_path, monkeypatch, NAT_WAIT, VARS)
    ruled = T._no_ip_already_excluded(pid)
    joined = " ".join(ruled).lower()
    assert "guest agent" not in joined, (
        "the absence of the guest agent is still printed as a cause ruled out, "
        f"and on a bridged network it is the cause: {ruled}")


def test_the_bridged_case_is_raised_as_a_candidate(tmp_path, monkeypatch):
    pid = _project(tmp_path, monkeypatch, NAT_WAIT, VARS)
    said = " ".join(T._no_ip_worth_checking(pid)).lower()
    assert "bridge" in said, f"the bridged network is never mentioned: {said}"
    assert "net-dumpxml" in said, \
        "it does not say how to settle it on the host"


def test_it_names_the_project_s_own_network(tmp_path, monkeypatch):
    pid = _project(tmp_path, monkeypatch, NAT_WAIT, VARS)
    said = " ".join(T._no_ip_worth_checking(pid))
    assert "homelab" in said, \
        f"the operator has to guess which network it means: {said}"


def test_a_project_already_using_the_agent_is_not_lectured(tmp_path, monkeypatch):
    pid = _project(tmp_path, monkeypatch, BRIDGE_AGENT, VARS)
    assert T._no_ip_worth_checking(pid) == [], \
        "a bridge-mode project is being told to switch to bridge mode"


def test_the_real_rule_out_survives(tmp_path, monkeypatch):
    pid = _project(tmp_path, monkeypatch, NAT_WAIT, VARS)
    assert any("host CPU" in r for r in T._no_ip_already_excluded(pid)), \
        "host-passthrough genuinely does exclude the emulated-CPU abort"


def test_the_guidance_carries_both_sections(tmp_path, monkeypatch):
    pid = _project(tmp_path, monkeypatch, NAT_WAIT, VARS)
    text = "\n".join(T._no_ip_guidance(pid))
    assert "Worth checking FIRST" in text and "Already ruled out" in text, text


# ------------------------------------------------------------- the diagnostic

def test_the_diagnostic_asks_what_kind_of_network_it_is():
    sh = hypervisor.WHY_NO_IP_SH
    assert "net-dumpxml" in sh, (
        "the diagnostic still reads an empty lease table without ever asking "
        "whether that network HAS leases")
    assert sh.count("net-dumpxml") == 1, \
        "one lookup, in the session already open -- six failed logins get this host banned"


def test_a_bridged_network_stops_the_guest_being_blamed():
    sh = hypervisor.WHY_NO_IP_SH
    i = sh.index('S lease failed "$d ($mac) is running but has no lease')
    before = sh[max(0, i - 900):i]
    assert 'NETLEASES' in before, \
        "the 'look at the guest' verdict is still unconditional"
    assert 'NETLEASES" = no' in before or "NETLEASES\" = no" in before, \
        "there is no branch for a network that keeps no leases"


def test_the_new_step_has_a_label():
    assert "netmode" in hypervisor.BOOT_STEP_LABELS, \
        "the step would render as the raw key 'netmode' at an operator"
    assert hypervisor.BOOT_STEP_LABELS["netmode"].strip(), "the label is empty"


def test_every_step_the_script_emits_has_a_label():
    """The gap that once rendered 'fixed_vols' at an operator."""
    keys = set(re.findall(r"\bS ([a-z_]+) (?:ok|failed)\b", hypervisor.WHY_NO_IP_SH))
    missing = keys - set(hypervisor.BOOT_STEP_LABELS)
    assert not missing, f"steps with no label: {sorted(missing)}"
