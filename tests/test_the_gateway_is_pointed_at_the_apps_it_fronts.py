"""The gateway must be pointed AT the apps, not just told they exist.

Reported from a real Workstation as "after the update slep controller and
connect all seem to be down", with the portal showing red dots on exactly those
three and green on Flashback, Baseline and Visualizer.

That split is the whole diagnosis. Those three are the services behind the
`integrated` profile, and they are the three whose gateway upstream
docker-compose.yml defaults to host.docker.internal:<port> -- correct on a split
host, where each app is its own stack reached across the host. The other three
are service names in the base file and cannot go wrong. So the apps were fine
and the gateway was looking in the wrong place, which is what
docker-compose.integrated.yml exists to fix and what its own header predicts
word for word:

    the gateway goes on dialling host.docker.internal:8800, finds nothing
    listening now that the app is a service on this network, and every app
    reports down on a platform that is running perfectly well

The cause was that only HALF of that switch was ever persisted. COMPOSE_PROFILES
went into SLOP's .env, so every compose command carries the profile. The overlay
was left to be passed as `-f`, and sysiblectl is the only thing that passes it --
while the updater runs `docker compose up -d --build` from a literal argv it
deliberately does not let callers extend. So an automatic update recreated the
gateway without the overlay and took all three apps off the portal.

A restart does not clear it, which is why it survived one: a restart keeps the
environment the container was CREATED with.

Run: pytest tests/
"""
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "updater"))
from backend import wiring                                    # noqa: E402

INSTALL = (REPO / "install.sh").read_text(encoding="utf-8")
MIGRATE = (REPO / "tools" / "migrate-to-integrated").read_text(encoding="utf-8")
JOBS = (REPO / "updater" / "backend" / "jobs.py").read_text(encoding="utf-8")
OVERLAY = "docker-compose.integrated.yml"


# ---- the overlay the gateway needs actually says what this test assumes ----

def test_the_overlay_is_what_moves_the_upstreams():
    """If this file stopped carrying the upstreams, persisting it would be
    pointless and every assertion below would be testing nothing."""
    text = (REPO / OVERLAY).read_text(encoding="utf-8")
    for var in ("SLOP_CONTROLLER_UPSTREAM", "SLOP_SLEP_UPSTREAM", "SLOP_CONNECT_UPSTREAM"):
        assert var in text, f"{OVERLAY} no longer sets {var}"
    base = (REPO / "docker-compose.yml").read_text(encoding="utf-8")
    assert "host.docker.internal:8800" in base, (
        "docker-compose.yml no longer defaults the controller upstream to the "
        "host, so the failure this guards against may have moved")


# ---- plan_overlay ----------------------------------------------------------

def test_an_integrated_host_gets_the_overlay():
    assert wiring.plan_overlay({"SYSIBLE_INTEGRATED": "1"}, True) == {
        "COMPOSE_FILE": f"docker-compose.yml:{OVERLAY}"}


def test_the_base_file_is_kept_alongside_it():
    """COMPOSE_FILE REPLACES the default rather than adding to it, so naming the
    overlay alone leaves a project with no services in it at all."""
    got = wiring.plan_overlay({"SYSIBLE_INTEGRATED": "1"}, True)["COMPOSE_FILE"]
    assert got.split(":")[0] == "docker-compose.yml", (
        f"COMPOSE_FILE={got} drops the base compose file")


@pytest.mark.parametrize("env", [{}, {"SYSIBLE_INTEGRATED": "0"}])
def test_a_split_host_is_left_alone(env):
    """host.docker.internal is the CORRECT upstream there."""
    assert wiring.plan_overlay(env, True) == {}


def test_a_checkout_without_the_overlay_is_left_alone():
    """A COMPOSE_FILE naming a file that is not there makes EVERY compose
    command in that directory fail — including the ones used to recover."""
    assert wiring.plan_overlay({"SYSIBLE_INTEGRATED": "1"}, False) == {}


def test_an_operators_own_compose_file_is_added_to_not_replaced():
    assert wiring.plan_overlay(
        {"SYSIBLE_INTEGRATED": "1", "COMPOSE_FILE": "mine.yml"}, True) == {
            "COMPOSE_FILE": f"mine.yml:{OVERLAY}"}


def test_it_is_idempotent():
    assert wiring.plan_overlay(
        {"SYSIBLE_INTEGRATED": "1", "COMPOSE_FILE": f"docker-compose.yml:{OVERLAY}"},
        True) == {}


def test_the_layout_can_say_so_when_the_flag_is_missing():
    """Same rescue plan_profile has: a .env that lost SYSIBLE_INTEGRATED is not
    a split host, and reading it as one is how this stays broken."""
    assert wiring.plan_overlay({}, True, True) == {
        "COMPOSE_FILE": f"docker-compose.yml:{OVERLAY}"}


# ---- repair_overlay, which is what jobs.py calls ---------------------------

def _host(tmp_path, env_text):
    slop = tmp_path / "slop"
    slop.mkdir()
    (slop / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    (slop / OVERLAY).write_text("services: {}\n", encoding="utf-8")
    (slop / ".env").write_text(env_text, encoding="utf-8")
    return slop


def test_repair_writes_it_and_then_leaves_it_alone(tmp_path):
    slop = _host(tmp_path, "SYSIBLE_INTEGRATED=1\n")
    changes, notes = wiring.repair_overlay(slop)
    assert changes == {"COMPOSE_FILE": f"docker-compose.yml:{OVERLAY}"}, (
        f"repair_overlay did nothing on an integrated host: {changes} {notes}")
    assert f"COMPOSE_FILE=docker-compose.yml:{OVERLAY}" in \
        (slop / ".env").read_text(encoding="utf-8")
    assert wiring.repair_overlay(slop) == ({}, []), "repair_overlay is not idempotent"


def test_repair_declines_when_the_overlay_is_not_in_the_checkout(tmp_path):
    slop = _host(tmp_path, "SYSIBLE_INTEGRATED=1\n")
    (slop / OVERLAY).unlink()
    assert wiring.repair_overlay(slop) == ({}, []), (
        "a COMPOSE_FILE naming a missing file breaks every compose command there")


def test_repair_says_what_it_fixed(tmp_path):
    _, notes = wiring.repair_overlay(_host(tmp_path, "SYSIBLE_INTEGRATED=1\n"))
    assert notes and "host.docker.internal" in notes[0], (
        f"the log does not name the symptom an operator saw: {notes}")


# ---- and it is actually called, at install, migrate and update -------------

def test_the_installer_writes_both_halves():
    assert re.search(r'_upsert_kv "\$ENV_FILE" COMPOSE_PROFILES integrated', INSTALL), \
        "the profile half moved; this test no longer proves they travel together"
    assert re.search(r'_upsert_kv "\$ENV_FILE" COMPOSE_FILE \S*' + re.escape(OVERLAY), INSTALL), (
        "install.sh writes COMPOSE_PROFILES but not COMPOSE_FILE, so the very "
        "first automatic update recreates the gateway dialling the host")


def test_the_gui_restart_path_repairs_it_too():
    """`recreate` from Software & services replaces the gateway container, so it
    is the other verb that can leave it dialling the host."""
    assert "wiring.repair_overlay()" in JOBS, (
        "a GUI restart/recreate does not repair the overlay, so the symptom "
        "comes straight back the next time that button is pressed")


def test_the_migration_writes_it_too():
    assert OVERLAY in MIGRATE and "COMPOSE_FILE" in MIGRATE, (
        "a host migrated to the integrated layout gets the profile and not the "
        "overlay, which is the reported failure exactly")


def test_an_update_repairs_it_before_it_builds():
    """After the build is too late: the gateway has already been recreated."""
    # The CALL, not the name. Anchoring on the bare name passed against a build
    # whose call had been removed and only the comment above it left behind —
    # caught by reverting this very fix to check the test could see it.
    assert "wiring.repair_overlay(root)" in JOBS, "nothing repairs the overlay on update"
    assert JOBS.index("wiring.repair_overlay(root)") < \
        JOBS.index('"docker", "compose", "up", "-d", "--build"'), (
        "repair_overlay runs after the build, so the gateway is recreated with "
        "the old environment and the fix lands one update late")
