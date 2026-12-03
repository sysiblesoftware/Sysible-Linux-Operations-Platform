"""The TLS cert covers the names this controller is reached by inside the stack.

REPORTED, eventually, as the real text of a failure that had been chased for
days under three wrong diagnoses:

    SSLError: _PinnedHTTPSPool(host='controller', port=9000) ...
    certificate verify failed: Hostname mismatch, certificate is not valid
    for 'controller'

Sysible Connect dials the compose SERVICE ALIAS, https://controller:9000 --
that is the default of SYSIBLE_CONNECT_CONTROLLER_URL. The certificate covered
localhost, 127.0.0.1, the CONTAINER name from $(hostname) (sysible-controller),
the container IPs, and whatever SYSIBLE_CONTROLLER_HOSTNAMES held. "controller"
is a different name from "sysible-controller", so it was in none of them, and
every in-stack HTTPS call failed verification regardless of credentials.

It presented as an authentication or import problem -- hosts in the Controller,
never in Connect -- and survived several rounds of diagnosis because every probe
used `curl -k`, which skips precisely the check that was failing. The transport
looked healthy at 200 each time.

required_cert_addresses' docstring already said SYSIBLE_TLS_HOSTS carried "the
INTERNAL service names (in a container the console reaches the controller as
https://controller:9000); dropping those breaks every in-cluster call after a
regen". The mechanism was right and the wiring was absent: docker-compose.yml
never passed SYSIBLE_TLS_HOSTS into the container, so os.getenv returned nothing
and the sentence described something that could not happen.

So the in-stack names are no longer configuration. They are a fact about the
compose topology, and leaving a fact about the topology to an env var an
operator can overwrite -- or a compose file can forget -- is what lost them.

Run: pytest tests/test_the_cert_covers_the_name_the_stack_dials.py
"""
import pathlib

import pytest

from backend.agent_bundle import IN_STACK_NAMES, required_cert_addresses

ENTRYPOINT = (pathlib.Path(__file__).resolve().parent.parent / "docker"
              / "entrypoint.sh").read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def _no_tls_hosts(monkeypatch):
    # The state every real stack was in: the variable was never passed in.
    monkeypatch.delenv("SYSIBLE_TLS_HOSTS", raising=False)


def test_the_service_alias_is_covered_without_any_env():
    got = required_cert_addresses({"address": "10.0.0.5"})
    assert "controller" in got, (
        "the cert would not be valid for https://controller:9000, which is what "
        f"every co-located app dials -- got {got}")


def test_the_container_name_is_covered_too():
    got = required_cert_addresses({"address": "10.0.0.5"})
    assert "sysible-controller" in got


def test_the_saved_address_still_leads():
    # Agents reach the controller by its routable address; that must not be
    # displaced by the in-stack names.
    got = required_cert_addresses({"address": "10.0.0.5"})
    assert got[0] != "controller", f"the saved address lost its place: {got}"


def test_the_names_are_not_duplicated_when_the_env_also_lists_them(monkeypatch):
    monkeypatch.setenv("SYSIBLE_TLS_HOSTS", "controller, sysible-controller")
    got = required_cert_addresses({"address": "10.0.0.5"})
    for n in IN_STACK_NAMES:
        assert got.count(n) == 1, f"{n} appears {got.count(n)} times: {got}"


def test_an_operator_env_is_still_honoured(monkeypatch):
    monkeypatch.setenv("SYSIBLE_TLS_HOSTS", "controller.example.com")
    got = required_cert_addresses({"address": "10.0.0.5"})
    assert "controller.example.com" in got
    assert "controller" in got, "the in-stack names were displaced by the env"


def test_the_first_cert_covers_the_alias_too():
    """The entrypoint issues the cert at first start and never rotates it.

    Fixing only required_cert_addresses would mean every NEW install still came
    up broken and had to be repaired by hand from the console.
    """
    at = ENTRYPOINT.index('SAN="DNS:localhost')
    line = ENTRYPOINT[at:ENTRYPOINT.index("\n", at)]
    assert "DNS:controller" in line, f"the first cert omits the alias: {line}"
    assert "DNS:sysible-controller" in line, \
        f"the first cert omits the container name: {line}"


def test_the_entrypoint_still_covers_localhost_and_its_own_host():
    at = ENTRYPOINT.index('SAN="DNS:localhost')
    line = ENTRYPOINT[at:ENTRYPOINT.index("\n", at)]
    for want in ("DNS:localhost", "IP:127.0.0.1", "$(hostname)"):
        assert want in line, f"{want} was dropped from the SAN: {line}"


def test_the_cert_is_still_not_rotated_on_restart():
    # "never rotate a pinned cert" is load-bearing: agents pin it.
    assert 'if [[ ! -f "$CERT_FILE" || ! -f "$KEY_FILE" ]]; then' in ENTRYPOINT, \
        "the entrypoint may now overwrite a cert the fleet has pinned"
