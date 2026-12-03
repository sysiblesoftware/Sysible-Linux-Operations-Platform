"""A Sysible Server virtual image must ship with no credential, and must boot.

Two separate promises, and each has a way of being broken quietly:

  * NO CREDENTIAL. The image is installed with nobody watching, so d-i's
    password question is answered with a random string that is discarded. If a
    real hash were ever committed into the build preseed, every copy of every
    image built from it would share one known password and nothing would look
    wrong.

  * IT BOOTS. The build preseed is delivered by preseed/url, which REPLACES the
    file=/cdrom/preseed.cfg the ISO ships -- and that shipped file is where all
    the bootloader work lives (grub-installer/force-efi-extra-removable, the
    BIOS grub-pc-bin workaround, the late_command that guarantees an MBR). Lose
    it and the installer still succeeds; the disk just has nothing to boot.

Both are asserted against the source because neither can be caught by running
the build: the first produces a working image and the second produces one that
installs cleanly and then does not come up.

Run: pytest tests/test_a_server_image_carries_no_credential.py
"""
import os
import re

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DIR = os.path.join(HERE, "artifacts", "server-image")


def _read(name):
    with open(os.path.join(DIR, name), encoding="utf-8") as fh:
        return fh.read()


@pytest.fixture(scope="module")
def preseed():
    return _read("preseed.cfg")


@pytest.fixture(scope="module")
def build():
    return _read("build.sh")


def _directives(text):
    """The preseed's actual directives, without comments or blank lines."""
    return [ln.strip() for ln in text.splitlines()
            if ln.strip() and not ln.strip().startswith("#")]


# --- it boots ----------------------------------------------------------------
def test_the_shipped_preseed_is_included_before_anything_overrides_it(preseed):
    """preseed/url replaces file=, so the include is the only thing keeping the
    ISO's bootloader fixes. FIRST, because an include is processed where it
    appears and later values win -- after the overrides it would put back the
    ISO's "ask for the hostname", and the build would hang for ever."""
    first = _directives(preseed)[0]
    assert first == "d-i preseed/include string /cdrom/preseed.cfg", first


def test_the_build_preseed_never_sets_late_command(preseed):
    """There is only one preseed/late_command. Setting it here would REPLACE the
    shipped bootloader install rather than add to it, and the image would install
    perfectly and then not boot."""
    # DIRECTIVES, not the file text: the comment above it in preseed.cfg says
    # "this file sets NO preseed/late_command, deliberately", and matching prose
    # instead of code is a trap this repository has sprung several times -- a
    # test that fails on the explanation of why something is absent.
    assert not [d for d in _directives(preseed) if "late_command" in d], \
        "setting late_command here silently drops the ISO's bootloader work"


def test_partitioning_is_answered(preseed):
    """The ISO preseeds no partman at all, so an unattended install stops dead
    on the first partitioning question."""
    for key in ("partman-auto/disk", "partman-auto/method", "partman/confirm"):
        assert key in preseed, f"{key} is unanswered, so the build will hang"


# --- no credential -----------------------------------------------------------
def test_the_password_is_a_placeholder_not_a_hash(preseed):
    """The one that matters. A committed hash would give every image built from
    this the same known password."""
    line = [d for d in _directives(preseed) if "user-password-crypted" in d]
    assert len(line) == 1, line
    assert "@@SYSIBLE_BUILD_CRYPT@@" in line[0], line[0]
    # No crypt hash anywhere in the file, under any directive.
    assert not re.search(r"\$[1256][ay]?\$[^\s]{10,}", preseed), \
        "something that looks like a password hash is committed in this preseed"


def test_the_build_substitutes_a_fresh_random_password_each_run(build):
    assert "openssl rand" in build, "the password is not random"
    assert "@@SYSIBLE_BUILD_CRYPT@@" in build, "nothing substitutes the placeholder"
    assert "the crypt placeholder was not substituted" in build, \
        "a failed substitution would ship the literal placeholder as the hash"


def test_the_build_locks_the_account(build):
    assert "passwd -l sysible" in build, \
        "without this the random build password is a live credential"


def test_the_build_refuses_to_publish_an_unlocked_image(build):
    """virt-customize failing after a successful install is the dangerous case:
    the image exists and has a password that was never meant to work."""
    assert "the image is installed but NOT locked" in build


# --- a clone is not a copy ----------------------------------------------------
def test_identity_is_reset_so_clones_are_not_twins(build):
    """Every clone would otherwise share one ssh host key -- so host-key trust
    breaks for all of them at once -- and one machine-id, so DHCP hands them the
    same lease."""
    assert "rm -f /etc/ssh/ssh_host_*" in build
    assert "/etc/machine-id" in build


# --- the first-boot step ------------------------------------------------------
def test_the_first_boot_step_runs_once_and_holds_the_login(build):
    unit = _read("firstboot-credentials.service")
    assert "ConditionPathExists=/etc/sysible/credentials.wanted" in unit, \
        "without the condition it asks again on every boot"
    assert "Before=getty@tty1.service" in unit, \
        "a login prompt offered before this presents an account that cannot be used"
    assert "StandardInput=tty-force" in unit, "it cannot ask anything without a tty"


def test_the_marker_is_removed_only_after_the_password_is_set(build):
    """A power cut mid-answer must leave the machine asking again, not locked
    out for good."""
    script = _read("firstboot-credentials")
    set_at = script.index("passwd \"$USER_NAME\"")
    rm_at = script.index('rm -f "$MARK"')
    assert set_at < rm_at, "the marker is removed before the password is set"
    assert script.index("passwd -u") < rm_at
    # And unlocking must not come first, or it would accept an empty password.
    assert set_at < script.index("passwd -u"), \
        "the account is unlocked before a password exists"
