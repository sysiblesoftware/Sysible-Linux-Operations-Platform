"""SLOP's Controller is the source; the standalone repo is a published copy.

Decided: "only work in slop publish outward". Before there was a publish step the
two trees were kept in step by hand, which is to say not kept in step — a feature
landed in one and was missing from the other, and the only way to find out was for
somebody to hit the missing half. That happened three times in a single day: the
airgap guards, a whole set of test files, and the Copy buttons.

These tests drive tools/publish-controller.py against a throwaway target, so they
do not need the standalone checkout to be present and never touch it.
"""
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "publish-controller.py"
SRC = ROOT / "apps" / "controller"


def _run(target, *args):
    p = subprocess.run([sys.executable, str(TOOL), str(target), *args],
                       capture_output=True, text=True, timeout=300)
    return p


@pytest.fixture()
def target(tmp_path):
    """A pretend standalone checkout, seeded with a full publish."""
    t = tmp_path / "Sysible-Controller"
    (t / ".git").mkdir(parents=True)
    # the files the standalone repo owns have to exist for the pin check
    (t / "requirements.txt").write_text((SRC / "requirements.txt").read_text(encoding="utf-8"),
                                        encoding="utf-8")
    _run(t)
    return t


def test_the_tool_exists_and_runs():
    assert TOOL.exists(), "there is no publish step, so the trees are kept in step by hand"
    assert _run(Path("/nonexistent")).returncode == 2


def test_it_refuses_a_target_that_is_not_a_checkout(tmp_path):
    p = _run(tmp_path)
    assert p.returncode == 2
    assert "not a git checkout" in p.stderr


def test_a_fresh_target_is_brought_fully_up_to_date(target):
    p = _run(target, "--check")
    assert p.returncode == 0, p.stdout + p.stderr
    assert "in step" in p.stdout


def test_a_changed_file_is_detected_and_republished(target):
    victim = target / "webgui" / "frontend" / "src" / "components" / "CopyButton.jsx"
    assert victim.exists(), "the publish did not copy the frontend"
    victim.write_text(victim.read_text(encoding="utf-8") + "\n// drifted\n", encoding="utf-8")
    chk = _run(target, "--check")
    assert chk.returncode == 1, "drift went unnoticed"
    assert "CopyButton.jsx" in chk.stdout
    assert _run(target).returncode == 0
    assert "drifted" not in victim.read_text(encoding="utf-8")


def test_a_file_missing_downstream_is_detected(target):
    victim = target / "webgui" / "frontend" / "src" / "components" / "CopyButton.jsx"
    victim.unlink()
    chk = _run(target, "--check")
    assert chk.returncode == 1
    assert "new" in chk.stdout and "CopyButton.jsx" in chk.stdout


def test_check_changes_nothing(target):
    victim = target / "webgui" / "frontend" / "src" / "components" / "CopyButton.jsx"
    victim.write_text("drifted", encoding="utf-8")
    _run(target, "--check")
    assert victim.read_text(encoding="utf-8") == "drifted", "--check wrote to the target"


# ------------------------------------------------- what must never be published

def test_runtime_state_is_never_published(tmp_path):
    """A vendored copy of somebody's sysible.db or controller_secret.key is at best
    noise and at worst a leaked secret."""
    sys.path.insert(0, str(ROOT / "tools"))
    import importlib.util
    spec = importlib.util.spec_from_file_location("pubctl", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    published = set(mod.publishable(SRC))
    for forbidden in ("backend/sysible.db", "run/controller_secret.key"):
        assert forbidden not in published, "%s would be published" % forbidden
    for rel in published:
        assert not rel.startswith("run/"), rel
        assert "__pycache__" not in rel and "node_modules" not in rel, rel
        assert not rel.endswith((".pyc", ".key", ".db", ".log")), rel
        assert "/dist/" not in rel and not rel.startswith("dist/"), rel


def test_the_frontend_and_the_tests_are_published(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("pubctl2", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    published = set(mod.publishable(SRC))
    assert any(r.startswith("webgui/frontend/src/") for r in published)
    assert any(r.startswith("tests/") for r in published)
    assert any(r.startswith("backend/") and r.endswith(".py") for r in published)


# ------------------------------------- what the standalone repo legitimately owns

def test_the_owned_files_are_real_and_explained():
    import importlib.util
    spec = importlib.util.spec_from_file_location("pubctl3", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    src_text = TOOL.read_text(encoding="utf-8")
    for rel in mod.OWNED_BY_STANDALONE:
        assert (SRC / rel).exists() or (SRC / rel).is_symlink(), (
            "%s is listed as owned downstream but does not exist upstream" % rel)
        assert rel.split("/")[-1] in src_text, (
            "%s is excluded from publishing with no comment saying why" % rel)


def test_the_dependency_pins_must_still_match(target):
    """Each repo may explain its pin in its own terms; a vendored copy of a
    vulnerable pin is still a vulnerable pin."""
    req = target / "requirements.txt"
    req.write_text(req.read_text(encoding="utf-8").replace("cryptography", "cryptografy"),
                   encoding="utf-8")
    p = _run(target, "--check")
    assert p.returncode == 1
    assert "PINS DIFFER" in p.stderr


def test_a_comment_only_difference_is_tolerated(target):
    req = target / "requirements.txt"
    req.write_text("# a different explanation entirely\n" + req.read_text(encoding="utf-8"),
                   encoding="utf-8")
    p = _run(target, "--check")
    assert p.returncode == 0, p.stdout + p.stderr


def test_a_working_agreement_is_never_published_over_another_repos():
    """A CLAUDE.md belongs to the repository it is in.

    This is not tidiness. The ISO-freeze rule was added to the standalone
    repo's working agreement on instruction; SLOP's vendored
    apps/controller/CLAUDE.md did not carry it yet, and because the publisher
    copies apps/controller/* over the standalone root, the next publish would
    have REPLACED that agreement with the copy that lacked the rule -- quietly
    deleting a rule somebody had just asked for.

    Both copies carry the rule now, and they are kept in step by hand. But
    "they happen to match today" is not a guarantee, so the file is excluded
    from publishing outright: no working agreement can overwrite another.
    """
    import importlib.util
    spec = importlib.util.spec_from_file_location("pubctl4", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert "CLAUDE.md" in mod.OWNED_BY_STANDALONE, (
        "CLAUDE.md is publishable again — a publish would overwrite the "
        "standalone repo's working agreement with SLOP's vendored copy"
    )


def test_both_working_agreements_carry_the_iso_freeze_rule():
    """Excluding the file from publishing stops one clobbering the other; it
    does nothing to keep them in step, so that is checked separately. Whoever
    reads either agreement must find the rule."""
    for p in (ROOT / "apps/controller/CLAUDE.md",
              ROOT / "CLAUDE.md"):
        if not p.is_file():
            continue
        text = p.read_text()
        assert "FREEZES" in text, (
            f"{p} no longer carries the ISO-freeze rule, so somebody reading "
            f"that agreement would not know not to commit during a build"
        )


def test_the_cli_is_published_and_not_hand_ported():
    """deploy/sysiblectl was excluded as "ported by hand", and it was not.

    The exclusion's stated reason was that the standalone copy has no `first-run`
    verb (it runs SLOP's install.sh, which that repo has none of). Measured, every
    part of that had lapsed: neither copy has a first-run branch any more, the
    standalone was 2154 lines against 2593 here with eleven functions missing and
    none of its own, and the test meant to catch the gap reads a path outside the
    repo and SKIPS whenever it is absent -- which in CI is always.

    The CLI is what an operator types. Letting it be the one file kept in step by
    hand, behind a guard that never ran, is how a Controller-only host ended up
    running an older CLI than a SLOP host with nothing saying so.
    """
    import importlib.util
    spec = importlib.util.spec_from_file_location("pubctl5", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert "deploy/sysiblectl" not in mod.OWNED_BY_STANDALONE, (
        "the CLI is excluded from publishing again — it will drift, and the only "
        "guard against that is a test that skips outside this machine")
    # The symlink stays excluded: copying it would replace a link with a file.
    assert "deploy/sysible_ctl" in mod.OWNED_BY_STANDALONE, (
        "deploy/sysible_ctl is a symlink to sysiblectl; publishing it would "
        "replace that link with a copy of the file")


def test_publishing_the_cli_carries_the_build_landed_check(target):
    """The specific fix that exposed this: a guard added to SLOP's CLI has to
    reach the published one, or it protects only half the installs."""
    cli = target / "deploy" / "sysiblectl"
    if not cli.exists():
        import pytest
        pytest.skip("the throwaway target has no CLI to compare")
    before = cli.read_text(encoding="utf-8")
    assert "_verify_build_landed" in (SRC / "deploy" / "sysiblectl").read_text(
        encoding="utf-8"), "SLOP's own CLI has lost the build-landed check"
    _run(target)
    assert "_verify_build_landed" in cli.read_text(encoding="utf-8"), \
        "the publish left the CLI behind"
    assert before != cli.read_text(encoding="utf-8") or "_verify_build_landed" in before


# --- what must never be published ------------------------------------------
# A drift alarm is only useful while it reports things that could actually be
# published. It was reporting backend/sysible.db-shm and backend/sysible.db-wal
# as "new" on every run: Path.suffix of "sysible.db-wal" is ".db-wal", not ".db",
# so SQLite's sidecars walked past the ".db" filter. Nothing was ever committed
# from them (both repos' .gitignore covers them, so `git add -A` on the target
# skipped them), but an alarm that cries wolf is one people stop reading -- which
# is the exact failure this tool was built to prevent.

def _publishable_module():
    """tools/publish-controller.py, imported despite the hyphen in its name."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("publish_controller", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _git_init(root):
    for args in (["init", "-q"], ["config", "user.email", "t@t"],
                 ["config", "user.name", "t"]):
        subprocess.run(["git", *args], cwd=root, check=True,
                       capture_output=True, timeout=60)


@pytest.mark.parametrize("name", ["sysible.db", "sysible.db-wal",
                                  "sysible.db-shm", "sysible.db-journal"])
def test_sqlite_files_are_never_publishable(tmp_path, name):
    mod = _publishable_module()
    src = tmp_path / "src"
    (src / "backend").mkdir(parents=True)
    (src / "backend" / name).write_bytes(b"\x00" * 16)
    (src / "backend" / "server.py").write_text("x = 1\n", encoding="utf-8")
    rels = set(mod.publishable(src))
    assert "backend/server.py" in rels, "the filter threw out real source"
    assert f"backend/{name}" not in rels, (
        f"{name} is publishable. A -wal can hold committed rows that have not been "
        "checkpointed into the database yet, so this must never leave the host."
    )


def test_anything_the_source_repo_ignores_is_never_publishable(tmp_path):
    """The .gitignore already states precisely what is runtime junk. Asking it
    beats maintaining a second, hand-written list that drifts behind it."""
    mod = _publishable_module()
    src = tmp_path / "src"
    (src / "junk").mkdir(parents=True)
    _git_init(src)
    (src / ".gitignore").write_text("junk/\nlocal-notes.txt\n", encoding="utf-8")
    (src / "junk" / "thing.txt").write_text("ignored", encoding="utf-8")
    (src / "local-notes.txt").write_text("ignored", encoding="utf-8")
    (src / "keep.py").write_text("x = 1\n", encoding="utf-8")
    rels = set(mod.publishable(src))
    assert "keep.py" in rels
    assert "junk/thing.txt" not in rels, "a gitignored directory was publishable"
    assert "local-notes.txt" not in rels, "a gitignored file was publishable"


def test_the_ignore_check_degrades_instead_of_exploding(tmp_path):
    """No git, or a directory that is not a repo, must not break publishing --
    it just falls back to the static lists, which is how this worked before."""
    mod = _publishable_module()
    src = tmp_path / "src"
    src.mkdir()
    (src / "keep.py").write_text("x = 1\n", encoding="utf-8")
    assert "keep.py" in set(mod.publishable(src))      # not a git repo at all
    assert mod._git_ignored(src, []) == set()          # nothing to ask about


# ---------------------------------------------------------------------------
# THE OTHER DIRECTION. Everything above asks whether the copy is BEHIND. Nothing
# asked whether the copy has something SLOP does not -- and `shutil.copy2` never
# deletes, so a file written straight into the published repo stayed there,
# unreported, for as long as nobody went looking.
#
# Measured when somebody finally did: RowMenu.jsx and the rewritten Enrolled
# Hosts and User & Group screens existed ONLY in the published copy. The console
# change was therefore in nothing the ISO builds, for ten days, while this
# suite was green. A one-route fix had gone the other way just as quietly.
# ---------------------------------------------------------------------------
def test_a_file_only_in_the_published_copy_is_reported(target):
    stray = target / "webgui" / "frontend" / "src" / "components" / "OnlyHere.jsx"
    stray.write_text("export default function OnlyHere() { return null; }\n",
                     encoding="utf-8")
    p = _run(target, "--check")
    assert p.returncode != 0, "a file SLOP does not have was not reported at all"
    assert "OnlyHere.jsx" in p.stderr, p.stdout + p.stderr
    assert "ONLY in the published" in p.stderr


def test_it_is_reported_without_being_deleted(target):
    """A tool cannot tell work that belongs upstream from a file that belongs on
    the owned list, and both answers are a person's to give. Deleting would also
    make one wrong entry on that list cost somebody their work."""
    stray = target / "tests" / "test_only_here.py"
    stray.write_text("def test_nothing():\n    pass\n", encoding="utf-8")
    p = _run(target)                      # a real publish, not --check
    assert stray.exists(), "the publish deleted a file it should only have reported"
    assert "test_only_here.py" in p.stderr


def test_the_standalone_guards_are_not_reported_as_drift(target):
    """The published repo keeps repo-scoped copies of guards that live at SLOP's
    root, because a Controller published on its own has no other way to run
    them. Those are not drift, and an alarm that cries wolf is one people stop
    reading -- which is the failure this whole tool exists to prevent."""
    import ast
    tool = ast.parse(TOOL.read_text(encoding="utf-8"))
    owned = None
    for node in ast.walk(tool):
        if isinstance(node, ast.Assign) and any(
                getattr(t, "id", "") == "STANDALONE_ONLY" for t in node.targets):
            owned = {ast.literal_eval(e) for e in node.value.elts}
    assert owned, "STANDALONE_ONLY is gone, so every repo-scoped guard is now drift"
    for rel in sorted(owned):
        assert not (SRC / rel).exists(), (
            f"{rel} is on STANDALONE_ONLY but SLOP has it too -- it should be "
            f"published like everything else")
        (target / rel).parent.mkdir(parents=True, exist_ok=True)
        (target / rel).write_text("def test_scoped_copy():\n    pass\n", encoding="utf-8")
    p = _run(target, "--check")
    assert p.returncode == 0, p.stdout + p.stderr


def test_no_published_file_links_outside_apps_controller():
    """A relative path that escapes apps/controller is true in ONE of the trees.

    apps/controller/docs/TROUBLESHOOTING.md pointed at
    ../../../docs/TROUBLESHOOTING.md -- SLOP's platform-wide guide, which from
    there resolves correctly here and lands outside the repository entirely once
    published. The publish put it in the standalone copy, where that link is
    broken, and it is read by somebody who is already stuck.

    Said in prose instead, which is true in both. This checks every publishable
    text file rather than the one that was wrong, because the next one will be a
    different file.
    """
    import importlib.util
    import re
    # The tool's filename has a hyphen, so it cannot be imported by name. Load
    # it rather than re-deriving which files publish: a second copy of that rule
    # here would be free to drift from the one that does the publishing, which
    # is the exact failure this whole file exists to catch.
    spec = importlib.util.spec_from_file_location("publish_controller", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    bad = []
    for rel in mod.publishable(SRC):
        if Path(rel).suffix.lower() not in (".md", ".html", ".htm", ".txt"):
            continue
        f = SRC / rel
        text = f.read_text(encoding="utf-8", errors="ignore")
        for m in re.finditer(r"""(?:\]\(|href=["'])([^)"'#]+)""", text):
            link = m.group(1).strip()
            if not link or "://" in link or link.startswith(("/", "mailto:", "data:")):
                continue
            if ".." not in link:
                continue
            resolved = (f.parent / link.split("#")[0]).resolve()
            try:
                resolved.relative_to(SRC.resolve())
            except ValueError:
                bad.append(f"{rel} -> {link}")
    assert not bad, (
        "these links leave apps/controller, so they break when the Controller "
        f"is published on its own: {bad}")
