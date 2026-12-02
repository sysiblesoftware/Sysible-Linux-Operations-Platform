"""SLOP must install on a stock Rocky or Ubuntu, not only on a Sysible ISO.

ASKED: "sysible workstation and server come with all the SLOP dependencies. What
if I installed slop on rocky or ubuntu? Would it fail for dependencies because
it's not baked into the install script?"

Host-side SLOP needs exactly three things -- git, docker, docker compose -- and
install.sh installs them across apt/dnf/yum/zypper/pacman/apk. Everything else
is inside the containers. But DOCKER was the exception: the package names tried
were `docker-ce ...` (which exists only once Docker's own repository is
configured -- Sysible ISOs configure it, a stock host does not) and `docker.io`,
which is a Debian/Ubuntu name. So:

  * Ubuntu resolved `docker.io docker-compose-v2` from universe and worked.
  * Rocky, Alma and CentOS Stream had no docker package under ANY of those names
    and stopped dead, pointing at the generic docs URL.

Now the installer adds Docker's own repository on an RPM host -- Docker's
documented procedure there, a vendor repo over HTTPS signed by Docker's key, not
a script piped into a root shell (that one stays opt-in) -- and when it still
cannot, it prints the commands for THIS distribution instead of a URL that is
correct everywhere and actionable nowhere.

Run: pytest tests/test_slop_installs_on_a_plain_rpm_host.py
"""
import os
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
INSTALL = REPO / "install.sh"
SRC = INSTALL.read_text(encoding="utf-8")


def _lib(tmp_path):
    """install.sh is a script, not a library — it runs work at top level. Extract
    just the functions under test so they can be driven directly."""
    wanted = ("_docker_repo_family", "_add_docker_repo_rpm", "_docker_install_hint")
    out = ["say() { printf '%s\\n' \"$*\"; }\n"]
    for name in wanted:
        m = re.search(rf"^{re.escape(name)}\(\) \{{.*?^\}}\n", SRC, re.S | re.M)
        assert m, f"{name} not found in install.sh"
        out.append(m.group(0))
    lib = tmp_path / "lib.sh"
    lib.write_text("".join(out))
    return lib


def _run(tmp_path, snippet, os_release=None, managers=("dnf",)):
    """Run a snippet against the extracted functions, with fake package managers
    on PATH and a chosen /etc/os-release."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    log = tmp_path / "pm.log"
    for m in managers:
        f = bindir / m
        f.write_text(f'#!/bin/sh\nprintf "{m} %s\\n" "$*" >> "{log}"\nexit 0\n')
        f.chmod(0o755)
    env = {"PATH": f"{bindir}:/usr/bin:/bin"}
    if os_release is not None:
        rel = tmp_path / "os-release"
        rel.write_text(os_release)
        env["SYSIBLE_OS_RELEASE"] = str(rel)
    r = subprocess.run(["sh", "-c", f'. "{_lib(tmp_path)}"\n{snippet}'],
                       capture_output=True, text=True, env=env, timeout=60)
    return r, (log.read_text() if log.exists() else "")


# ---- which repository each distribution takes -------------------------------
@pytest.mark.parametrize("os_release,expect", [
    ('ID=rocky\nID_LIKE="rhel centos fedora"\n', "centos"),
    ('ID=almalinux\nID_LIKE="rhel centos fedora"\n', "centos"),
    ('ID=centos\nID_LIKE="rhel fedora"\n', "centos"),
    ('ID=rhel\n', "rhel"),
    ('ID=fedora\n', "fedora"),
    # An unknown RHEL rebuild still gets there through ID_LIKE.
    ('ID=navix\nID_LIKE="rhel"\n', "centos"),
    ('ID=somefedora\nID_LIKE="fedora"\n', "fedora"),
])
def test_an_rpm_distribution_resolves_to_its_docker_repo(tmp_path, os_release, expect):
    r, _ = _run(tmp_path, "_docker_repo_family", os_release=os_release)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == expect, r.stdout


@pytest.mark.parametrize("os_release", [
    'ID=ubuntu\nID_LIKE=debian\n',
    'ID=debian\n',
    'ID=arch\n',
    'ID=alpine\n',
    # Amazon publishes no docker repo; `dnf install docker` is its own package.
    'ID=amzn\nID_LIKE="fedora"\n',
    '',
])
def test_a_distribution_with_no_docker_repo_says_so(tmp_path, os_release):
    """Returning 'centos' for Ubuntu would add a CentOS repo to an apt host."""
    r, _ = _run(tmp_path, "_docker_repo_family", os_release=os_release)
    assert r.returncode != 0, f"claimed a repo family: {r.stdout!r}"
    assert r.stdout.strip() == ""


def test_amazon_linux_is_held_out_deliberately(tmp_path):
    """It matches ID_LIKE=fedora, so without its own case it would be sent to
    Docker's fedora repo, which does not publish for it."""
    r, _ = _run(tmp_path, "_docker_repo_family",
                os_release='ID=amzn\nID_LIKE="fedora"\n')
    assert r.returncode != 0, r.stdout


# ---- adding it ---------------------------------------------------------------
def test_the_repo_is_added_with_dockers_own_url(tmp_path):
    r, log = _run(tmp_path, "_add_docker_repo_rpm",
                  os_release='ID=rocky\nID_LIKE="rhel centos fedora"\n')
    assert r.returncode == 0, r.stderr
    assert "config-manager" in log, log
    assert "https://download.docker.com/linux/centos/docker-ce.repo" in log, log


def test_it_installs_the_plugin_that_provides_config_manager(tmp_path):
    """`dnf config-manager` is not present on a minimal Rocky until
    dnf-plugins-core is."""
    _, log = _run(tmp_path, "_add_docker_repo_rpm",
                  os_release='ID=rocky\nID_LIKE="rhel"\n')
    assert "dnf-plugins-core" in log, log


def test_dnf5_spelling_is_tried_when_the_old_one_fails(tmp_path):
    """Fedora 41+ dropped `config-manager --add-repo` for
    `config-manager addrepo --from-repofile=`. Trying only the old one leaves the
    newest Fedora exactly where a stock Rocky was."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "pm.log"
    # A dnf that refuses the OLD spelling and accepts the new one.
    (bindir / "dnf").write_text(
        f'#!/bin/sh\nprintf "dnf %s\\n" "$*" >> "{log}"\n'
        'case "$*" in *"config-manager --add-repo"*) exit 1 ;; esac\n'
        'case "$*" in *"--add-repo"*) exit 1 ;; esac\nexit 0\n')
    (bindir / "dnf").chmod(0o755)
    rel = tmp_path / "os-release"
    rel.write_text('ID=fedora\n')
    r = subprocess.run(["sh", "-c", f'. "{_lib(tmp_path)}"\n_add_docker_repo_rpm'],
                       capture_output=True, text=True, timeout=60,
                       env={"PATH": f"{bindir}:/usr/bin:/bin",
                            "SYSIBLE_OS_RELEASE": str(rel)})
    text = log.read_text()
    assert r.returncode == 0, f"gave up on the dnf5 spelling:\n{text}"
    assert "addrepo --from-repofile=" in text, text
    assert "fedora/docker-ce.repo" in text, text


def test_yum_takes_the_yum_path(tmp_path):
    # yum-config-manager is a separate binary from yum, which is why yum-utils is
    # installed first; a fake that provides only `yum` tests nothing.
    r, log = _run(tmp_path, "_add_docker_repo_rpm",
                  managers=("yum", "yum-config-manager"),
                  os_release='ID=centos\nID_LIKE="rhel"\n')
    assert r.returncode == 0, r.stderr
    assert "yum-utils" in log, log


def test_a_host_with_neither_is_not_claimed_to_have_worked(tmp_path):
    r, _ = _run(tmp_path, "_add_docker_repo_rpm", managers=("apt-get",),
                os_release='ID=rocky\nID_LIKE="rhel"\n')
    assert r.returncode != 0


# ---- and the remedy names THIS distribution ---------------------------------
def test_an_rpm_host_is_told_the_three_commands(tmp_path):
    r, _ = _run(tmp_path, "_docker_install_hint",
                os_release='ID=rocky\nID_LIKE="rhel centos fedora"\n')
    out = r.stdout
    assert "dnf config-manager --add-repo" in out, out
    assert "download.docker.com/linux/centos/docker-ce.repo" in out, out
    assert "docker-compose-plugin" in out, out
    assert "systemctl enable --now docker" in out, out


def test_arch_is_told_a_package_name_not_a_repo(tmp_path):
    r, _ = _run(tmp_path, "_docker_install_hint", managers=("pacman",),
                os_release='ID=arch\n')
    assert "pacman -S docker" in r.stdout, r.stdout


def test_alpine_is_told_its_own(tmp_path):
    r, _ = _run(tmp_path, "_docker_install_hint", managers=("apk",),
                os_release='ID=alpine\n')
    assert "apk add docker" in r.stdout, r.stdout


def test_an_unknown_host_still_gets_the_official_url(tmp_path):
    """The generic answer is the right LAST answer, not the only one."""
    r, _ = _run(tmp_path, "_docker_install_hint", managers=(),
                os_release='ID=plan9\n')
    assert "docs.docker.com/engine/install" in r.stdout, r.stdout


# ---- the installer still tries, in the right order --------------------------
def test_the_vendor_script_is_still_opt_in():
    """Adding a signed vendor REPO automatically is defensible; piping remote
    code into a root shell is not, and that distinction must survive this."""
    # The INVOCATION, not the paragraph above it explaining why it is a last
    # resort: the first "get.docker.com" in this file is a comment, so a search
    # from the top measures prose. (It did.)
    i = SRC.index("curl -fsSL https://get.docker.com")
    assert "SYSIBLE_ALLOW_DOCKER_CONVENIENCE_SCRIPT" in SRC[i - 1200:i + 400]


def test_the_repo_is_tried_before_the_convenience_script():
    """Otherwise a host that could have had Docker from its own vendor repo is
    sent to curl | sh instead."""
    assert SRC.index("_add_docker_repo_rpm;") < SRC.index(
        "curl -fsSL https://get.docker.com")


def test_a_plain_docker_package_is_tried_too():
    """`docker` is the name on Arch, Alpine and Amazon Linux, and was in none of
    the three attempts."""
    i = SRC.index("# 1b)")
    assert "_pm_install docker " in SRC[i:i + 900] or "_pm_install docker\n" in SRC[i:i + 900]
