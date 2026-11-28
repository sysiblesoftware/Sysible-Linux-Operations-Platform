"""`sysiblectl backup` wrote a world-readable archive of the platform's keys.

Found by the QA sweep while proving SLEP's "encrypted at rest" claim. The
encryption itself is sound — a canary written through the API appears in no
file in the data dir, not the DB, not the WAL. But the data dir is a docker
volume, and the command an operator runs to back it up was:

    docker run --rm -v "$vol:/data:ro" -v "$PWD:/backup" alpine \
        tar czf "/backup/$file" -C /data .

tar inside the container runs as root with the default umask 022, so the
archive landed in the operator's current directory at **0644**.

What is in it:

  * slep-data        vault.key — the master key for every secret in SLEP's
                     vault, sitting beside the database it encrypts — plus the
                     console's TLS key
  * slop-caddy-data  the front door's internal CA key (mint a trusted cert for
                     any name in the platform)
  * slop-tls         the operator's own certificate and private key
  * sysible-data     the install API key and the per-host SSH keys
  * slop-idp-data    the user database

Every one of those files is 0600 in the volume, and tar PRESERVES those modes
inside the archive. That is the trap rather than the mitigation: it makes
extraction look safe while the archive itself hands the vault master key to any
local user who runs `tar xzf` on it. Encryption at rest that ships the key in
the same tarball is decoration.

The Controller's own tools/backup_lib.py reached the right conclusion already:
it opens its archive `0o600` and its header says a full backup "contains private
keys and the vault master key — it is as sensitive as the controller itself."
Both files were internally consistent and one of them was wrong — the same shape
as Connect printing its first password while the IdP's comment explained why not
to. It only shows up looking ACROSS components.

These tests EXECUTE the command lifted out of the script rather than grepping
for `umask`, so dropping the umask fails them even if the word stays in a
comment nearby.
"""
import os
import pathlib
import re
import stat
import subprocess

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
CTL = REPO / "apps" / "controller" / "deploy" / "sysiblectl"


def _p_backup() -> str:
    """The body of p_backup(), as shipped."""
    src = CTL.read_text(encoding="utf-8")
    m = re.search(r"^p_backup\(\) \{\n(.*?)^\}", src, re.S | re.M)
    assert m, "p_backup() not found in %s" % CTL
    return m.group(1)


def _archive_command() -> str:
    """The `sh -c '...'` script the container runs to build the archive.

    Lifted from the shipped source so these tests exercise the real command. If
    it is rewritten in a way this cannot find, that is a failure and not a skip:
    silently testing nothing is how this bug survived in the first place.
    """
    body = _p_backup()
    m = re.search(r"sh -c '([^']*)'", body)
    assert m, ("no `sh -c '...'` found in p_backup — the archive is being built "
               "some other way and this test no longer covers it:\n%s" % body)
    return m.group(1)


@pytest.fixture()
def volume(tmp_path):
    """A stand-in for a product's data volume, with the modes it really has."""
    data, backup = tmp_path / "data", tmp_path / "backup"
    data.mkdir(), backup.mkdir()
    for name in ("vault.key", "slep.sqlite3", "tls.key"):
        f = data / name
        f.write_text("sensitive-%s\n" % name)
        f.chmod(0o600)
    return data, backup


def _run_archive(script, data, backup, filename="slep-data-backup-x.tgz"):
    """Run the lifted script the way the container does: /data and /backup are
    the two mounts, and the filename arrives as $1."""
    script = script.replace("/backup/", str(backup) + "/").replace("/data", str(data))
    # umask 022 around it, which is what the container starts from — so a script
    # that does NOT set its own umask produces the 0644 this test is about.
    old = os.umask(0o022)
    try:
        subprocess.run(["sh", "-c", script, "sh", filename], check=True,
                       capture_output=True)
    finally:
        os.umask(old)
    return backup / filename


def test_the_archive_is_not_readable_by_other_local_users(volume):
    """The bug, pinned by running the real command. 0644 here means any local
    user reads SLEP's vault master key out of the backup."""
    data, backup = volume
    archive = _run_archive(_archive_command(), data, backup)
    mode = stat.S_IMODE(archive.stat().st_mode)
    assert not (mode & 0o077), (
        "the backup archive is mode %o — group/other can read it, and it "
        "contains the vault master key" % mode)
    assert mode == 0o600, "expected 0600, got %o" % mode


def test_the_archive_still_preserves_the_modes_inside_it(volume):
    """The fix must not trade one exposure for another: extraction has to keep
    putting vault.key back at 0600, not at the umask."""
    data, backup = volume
    archive = _run_archive(_archive_command(), data, backup)
    out = subprocess.run(["tar", "tzvf", str(archive)], check=True,
                         capture_output=True, text=True).stdout
    for line in out.splitlines():
        if line.rstrip().endswith("vault.key"):
            assert line.startswith("-rw-------"), (
                "vault.key is %s inside the archive" % line.split()[0])
            break
    else:
        pytest.fail("vault.key is not in the archive at all:\n%s" % out)


def test_a_volume_name_cannot_be_read_as_shell(volume, tmp_path):
    """The filename reaches the container as an ARGUMENT, not interpolated into
    the script text. A docker volume name is a tame charset today, so this is
    defence in depth rather than a live hole — but the old form put $file
    straight into the command string, and that is worth not going back to."""
    data, backup = volume
    canary = tmp_path / "INJECTED"
    evil = "x$(touch %s).tgz" % canary
    try:
        _run_archive(_archive_command(), data, backup, filename=evil)
    except subprocess.CalledProcessError:
        pass        # tar refusing a file by that literal name is the right answer
    assert not canary.exists(), "the filename was evaluated as shell"


def test_the_command_does_not_interpolate_the_filename_into_the_script():
    """The structural half of the test above: `$file` must be an argument."""
    body = _p_backup()
    cmd = re.search(r"docker run[^\n]*\\?\n?[^\n]*sh -c '[^']*'[^\n]*", body)
    assert cmd, "could not find the docker run line:\n%s" % body
    assert "${file}" not in cmd.group(0), (
        "the filename is interpolated into the container command again")


def test_there_is_a_chmod_backstop_for_a_target_that_already_exists():
    """`tar czf` over an existing file truncates it and keeps its mode, so a
    stale 0644 target would survive the umask."""
    body = _p_backup()
    assert re.search(r"chmod 600 \"\$PWD/\$file\"", body), (
        "no chmod backstop after the archive is written")


def test_the_operator_is_told_what_is_in_the_archive_once():
    """An operator who does not know the tarball holds the vault master key will
    leave it in a checkout. Said once after the loop, not once per volume — a
    product with eight volumes would otherwise print it eight times and train
    them to skip it."""
    body = _p_backup()
    assert "vault master key" in body, (
        "p_backup never says the archive contains key material")
    # The notice sits after the loop, guarded by a count, rather than inside it.
    assert re.search(r"done\n\s*if \(\( wrote > 0 \)\); then", body), (
        "the security notice is not printed once after the loop")


def test_both_copies_of_the_script_agree():
    """The vendored tree and the standalone Controller checkout ship the same
    command. A fix in one and not the other is the drift this platform keeps
    rediscovering — and here it would mean a host backing up its keys 0644
    depending on which copy installed it."""
    standalone = pathlib.Path("/home/user/Sysible-Controller/deploy/sysiblectl")
    if not standalone.exists():
        pytest.skip("standalone Controller checkout not present")
    other = re.search(r"^p_backup\(\) \{\n(.*?)^\}",
                      standalone.read_text(encoding="utf-8"), re.S | re.M)
    assert other, "p_backup() not found in the standalone copy"
    assert other.group(1) == _p_backup(), (
        "the two copies of p_backup have drifted")


def test_no_other_command_tars_a_volume_without_a_umask():
    """A second backup path added later would reintroduce this. Any
    `docker run ... tar c` that writes an archive has to set its own umask."""
    offenders = []
    for path in (CTL, REPO / "deploy" / "sysiblectl"):
        if not path.exists():
            continue
        src = path.read_text(encoding="utf-8")
        for m in re.finditer(r"docker run[^\n]*(?:\\\n[^\n]*)*", src):
            chunk = m.group(0)
            if re.search(r"\btar c", chunk) and "umask" not in chunk:
                offenders.append("%s: %s" % (path.name, chunk.strip()[:120]))
    assert not offenders, "archive written without a umask:\n" + "\n".join(offenders)
