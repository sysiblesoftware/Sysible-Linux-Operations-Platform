"""What goes into a root-capable container must be written down, not resolved.

apps/slep/backend/requirements.txt floated every one of its seven dependencies
with `>=`, so each image build installed whatever had been published that
morning -- into the container that runs operator-authored Terraform and Ansible
and holds the secrets vault. A bad release of any of them is a root-capable
container on the next rebuild, and nothing in the repository records what was
supposed to be there.

The sharper half: apps/controller/requirements.txt pins

    cryptography==50.0.2     # 49.0.0 carries PYSEC-2026-3552 (Bleichenbacher
                             # oracle in pkcs7_decrypt_*; fixed in 50.0.0). Kept
                             # in step with the standalone Controller -- a
                             # vendored copy of a vulnerable pin is still a
                             # vulnerable pin, AND NOTHING AUDITS THIS FILE.

...while SLEP asked for `cryptography>=42.0` and Connect for `cryptography>=42`
-- both of which install the version the Controller pins away from. Connect is
the component that does the TLS pinning and holds the Controller API key.

This is the thing that audits those files. It is deliberately narrow: it asks
that runtime dependencies be pinned and that every cryptography pin agree, not
that any particular version be current -- a test that fails when the world moves
is a test somebody switches off.

Run: pytest tests/test_the_platform_pins_what_it_installs.py
"""
import pathlib
import re

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
STANDALONE = REPO.parent / "Sysible-Controller"

# Not runtime, and deliberately not pinned:
#
#   *-dev.txt                 developer tooling; never in an image.
#   host_agent/requirements   installs on every managed host, on whatever distro
#                             and Python it has. An exact pin there is a wheel
#                             that may not exist for that platform; it is bounded
#                             (`requests>=2.31,<3`) rather than open.
EXEMPT = ("requirements-dev.txt", "host_agent/requirements.txt")

REQ_LINE = re.compile(r"^\s*([A-Za-z0-9._-]+)\s*(\[[^\]]*\])?\s*(.*)$")


def _files():
    out = []
    for root in (REPO, STANDALONE):
        if not root.exists():
            continue
        for f in root.rglob("requirements*.txt"):
            rel = str(f.relative_to(root))
            if any(part in str(f) for part in ("node_modules", ".venv", "site-packages")):
                continue
            if any(rel.endswith(e) for e in EXEMPT):
                continue
            out.append(f)
    return sorted(set(out))


def _deps(path):
    """[(name, specifier)] for the real dependency lines."""
    out = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        m = REQ_LINE.match(line)
        if m:
            out.append((m.group(1).lower(), m.group(3).strip()))
    return out


FILES = _files()


def test_there_are_requirements_files_to_check():
    assert len(FILES) >= 8, f"only {len(FILES)} found — this would pass vacuously"
    assert any("slep" in str(f) for f in FILES)
    assert any("connect" in str(f) for f in FILES)


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name + ":" + p.parent.name)
def test_every_runtime_dependency_is_pinned(path):
    floated = [f"{n}{s}" for n, s in _deps(path) if not s.startswith("==")]
    assert not floated, (
        f"{path} does not pin {floated}. A build installs whatever was published "
        f"that morning, and nothing here records what was meant to be there.")


def test_every_cryptography_pin_is_the_same_one():
    """A vendored copy of a vulnerable pin is still a vulnerable pin."""
    pins = {str(p): s for p in FILES for n, s in _deps(p) if n == "cryptography"}
    assert pins, "no file pins cryptography at all"
    assert len(set(pins.values())) == 1, (
        f"cryptography is pinned differently in different files: {pins}")


def test_the_cryptography_pin_is_above_the_one_with_the_known_oracle():
    """PYSEC-2026-3552 is fixed in 50.0.0, and the Controller's own comment says
    so. Asserted as a FLOOR, not an exact version: pinning the test to today's
    release makes it fail the next time somebody upgrades correctly."""
    pins = {s for p in FILES for n, s in _deps(p) if n == "cryptography"}
    for spec in pins:
        major = int(spec.removeprefix("==").split(".")[0])
        assert major >= 50, f"cryptography{spec} is at or below the PYSEC-2026-3552 release"


def test_the_two_controller_trees_agree_on_every_shared_pin():
    """The vendored and standalone Controllers are the same program; a pin that
    drifts between them is a difference nobody chose."""
    a = REPO / "apps/controller/requirements.txt"
    b = STANDALONE / "requirements.txt"
    if not b.exists():
        pytest.skip("the standalone Controller is not checked out beside this repo")
    da, db = dict(_deps(a)), dict(_deps(b))
    differing = {k: (da[k], db[k]) for k in set(da) & set(db) if da[k] != db[k]}
    assert not differing, f"the two Controller trees pin these differently: {differing}"
