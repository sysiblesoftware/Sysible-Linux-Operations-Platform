#!/usr/bin/env python3
"""Publish SLOP's vendored Controller out to the standalone Sysible-Controller repo.

Decided: "only work in slop publish outward". SLOP's apps/controller is the source;
the standalone repo is a published copy. Before this existed the two were kept in
step by hand, which is to say not kept in step — a feature landed in one and was
missing from the other, and the only way to find out was for somebody to hit the
missing half. It has happened three times in one day.

    tools/publish-controller.py /path/to/Sysible-Controller [--check]

--check reports what WOULD change and exits non-zero if anything would, so it can
run as a drift alarm without touching the target.

No rsync: it is not installed everywhere (including the container this was written
in), and a publish step that depends on a tool the machine may not have is a
publish step that silently does not run.
"""
import argparse
import filecmp
import os
import shutil
import subprocess
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "apps" / "controller"

# NEVER published. Build output, caches, and per-machine runtime state — a
# vendored copy of somebody's sysible.db or controller_secret.key is at best noise
# and at worst a leaked secret.
SKIP_DIRS = {".git", ".venv", "venv", "__pycache__", ".pytest_cache", "node_modules",
             "dist", "run", ".mypy_cache", ".ruff_cache"}
# ".db" alone was not enough. Path.suffix of "sysible.db-wal" is ".db-wal", not
# ".db", so SQLite's sidecars walked straight past this filter and --check
# reported backend/sysible.db-shm and backend/sysible.db-wal as publishable
# drift. Nothing was ever committed from them -- both repos' .gitignore
# covers *.db-wal and *.db-shm, so `git add -A` on the target skipped them --
# but a drift alarm that reports changes which can never be published is an
# alarm people learn to ignore, which is the failure this tool exists to stop.
SKIP_SUFFIX = {".pyc", ".pyo", ".log", ".key", ".db",
               ".db-wal", ".db-shm", ".db-journal"}
SKIP_NAMES = {".env", ".DS_Store"}

# The standalone repo legitimately owns these. They are NOT drift:
#   README.md         carries the MIT licence pointer; SLOP's copy has no LICENSE
#                     file beside it to point at.
#   requirements.txt  same pins, different comment — each explains the pin in the
#                     terms of its own repo's CI history. The PINS are compared.
#   deploy/sysible_ctl is a symlink to sysiblectl in both, so there is nothing to
#                     copy and copying it would replace a link with a file.
#
# deploy/sysiblectl USED TO BE ON THIS LIST and is not any more. The reason given
# was that the standalone copy has no `first-run` verb, because that verb runs
# SLOP's install.sh and this repo has none, and that "changes to it are ported by
# hand, and the test suite checks both copies carry them". Measured, all three
# parts of that had stopped being true:
#
#   * NEITHER copy has a first-run verb branch any more.
#   * The porting had not happened. The standalone copy was 2154 lines against
#     2593 here, missing eleven functions this one has -- including the
#     BuildKit/DNS diagnosis, the stripper for a build-time credential left in a
#     checkout, the first-run update offer and the build-landed check -- and
#     carrying NONE of its own. The five code lines unique to it were older forms
#     of lines that have since changed here; its volume backup, for instance, was
#     the version without `umask 077` and the 0600 chmod.
#   * The test that was supposed to catch that reads
#     /home/user/Sysible-Controller/deploy/sysiblectl and SKIPS when it is absent,
#     which in CI it always is. It has never run there.
#
# So the CLI publishes with the rest of apps/controller now, and the drift alarm
# covers it like everything else. A Controller-only host was running an older CLI
# than a SLOP host, and nothing anywhere said so.
#   CLAUDE.md         a WORKING AGREEMENT is per repository, and publishing one
#                     over another is a way to delete a rule somebody asked for.
#                     That nearly happened: the ISO-freeze rule was added to the
#                     standalone repo's agreement on instruction, SLOP's vendored
#                     apps/controller/CLAUDE.md did not have it yet, and a publish
#                     would have overwritten the rule with the copy that lacked
#                     it. The two are kept in step by hand (both carry the rule
#                     now), but neither is allowed to clobber the other.
OWNED_BY_STANDALONE = {"README.md", "requirements.txt", "CLAUDE.md",
                       "deploy/sysible_ctl"}

# Files the standalone repo legitimately has and SLOP does not. These are its
# own copies of guards that live at SLOP's ROOT, where they cover every app at
# once -- and where a published-alone Controller's CI cannot see them. A
# repo-scoped copy is the only way that repo gets the guard, so it is not drift.
#
# Anything NOT on this list that exists only downstream IS drift, and is now
# reported (see extras() below). That hole is how three console files and a
# whole component sat only in the published copy for ten days: the alarm asked
# "is the copy behind?" and never "does the copy have something we do not?".
STANDALONE_ONLY = {
    # SLOP's tests/test_a_validator_does_not_end_at_a_newline.py scans
    # apps/controller/{client,webgui,backend} among nine other areas.
    "tests/test_a_validator_does_not_end_at_a_newline.py",
    # SLOP's tests/test_every_button_calls_a_route_that_exists.py censuses
    # SLEP, Connect and the Controller together.
    "tests/test_every_button_calls_a_route_that_exists.py",
    # SLOP's tests/test_every_product_has_a_troubleshooting_guide.py covers all
    # four products' guides.
    "tests/test_the_controller_has_a_troubleshooting_guide.py",
}


def _git_ignored(root: Path, rels: list[str]) -> set[str]:
    """Of `rels`, the ones the repository at `root` ignores.

    The suffix and name lists above are a hand-maintained guess at what is
    runtime junk. The repository already states that, precisely, in its
    .gitignore -- so ask it, and stop maintaining the guess. Anything git
    ignores could not be committed on the target anyway (its .gitignore is a
    published copy of this one), so reporting it as drift is always wrong.

    Best effort: no git, no repo, or a git too old for --stdin just means the
    static lists above are all that filter, which is how this worked before.
    """
    if not rels:
        return set()
    try:
        r = subprocess.run(["git", "check-ignore", "--stdin"],
                           cwd=root, input="\n".join(rels), text=True,
                           capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return set()
    # 0 = some ignored, 1 = none ignored, anything else = it did not work.
    if r.returncode not in (0, 1):
        return set()
    return {ln.strip() for ln in r.stdout.splitlines() if ln.strip()}


def publishable(root: Path, exclude=None):
    """Every file under root that should be published, as paths relative to it.

    `exclude` defaults to the files the standalone repo owns. The reverse scan
    passes those PLUS the standalone's own guards, since neither is drift.
    """
    if exclude is None:
        exclude = OWNED_BY_STANDALONE
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            p = Path(dirpath) / name
            rel = p.relative_to(root).as_posix()
            if name in SKIP_NAMES or p.suffix in SKIP_SUFFIX:
                continue
            if rel in exclude:
                continue
            found.append(rel)
    ignored = _git_ignored(root, found)
    for rel in found:
        if rel not in ignored:
            yield rel


def extras(dst: Path):
    """Files the TARGET has that the source does not -- drift the other way.

    THE DIRECTION THIS TOOL USED TO BE BLIND TO. It only ever asked whether the
    copy was behind, and `shutil.copy2` never deletes, so anything written
    straight into the published repo stayed there, invisible, for as long as
    nobody looked. Measured when it was finally looked at: RowMenu.jsx and the
    rewritten Enrolled Hosts and User & Group screens existed ONLY in the
    published copy -- so the console change was in nothing the ISO builds -- and
    a one-route fix had gone the other way just as quietly.

    Reported, never deleted. A file here is either work that belongs upstream or
    a file that belongs on STANDALONE_ONLY, and a tool cannot tell which; both
    answers are a person's to give. Deleting would also make a mistaken entry on
    that list cost somebody their work.
    """
    have = set(publishable(SRC))
    out = []
    for rel in publishable(dst, exclude=OWNED_BY_STANDALONE | STANDALONE_ONLY):
        if rel not in have:
            out.append(rel)
    return out


def _pins(path: Path):
    """requirements.txt without comments or blank lines — the part that must match."""
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            out.append(line.replace(" ", ""))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("target", help="path to the standalone Sysible-Controller checkout")
    ap.add_argument("--check", action="store_true",
                    help="report what would change and exit non-zero if anything would")
    a = ap.parse_args()

    dst = Path(a.target).resolve()
    if not (dst / ".git").exists():
        print("refusing: %s is not a git checkout" % dst, file=sys.stderr)
        return 2

    changed, added = [], []
    for rel in publishable(SRC):
        s, d = SRC / rel, dst / rel
        if not d.exists():
            added.append(rel)
        elif not filecmp.cmp(s, d, shallow=False):
            changed.append(rel)

    # Pins must match even though the comments around them need not: a vendored
    # copy of a vulnerable pin is still a vulnerable pin.
    rc = 0
    sp, dp = _pins(SRC / "requirements.txt"), _pins(dst / "requirements.txt")
    if sp != dp:
        print("DEPENDENCY PINS DIFFER between the two requirements.txt:", file=sys.stderr)
        for line in sorted(set(sp) ^ set(dp)):
            print("   %s" % line, file=sys.stderr)
        print("   Reconcile by hand — this file is owned by the standalone repo.",
              file=sys.stderr)
        rc = 1

    only_there = extras(dst)
    if only_there:
        print("ONLY in the published Controller -- SLOP does not have these:",
              file=sys.stderr)
        for rel in only_there:
            print("   extra    %s" % rel, file=sys.stderr)
        print("   Publishing will NOT remove them. Either bring the work into",
              file=sys.stderr)
        print("   apps/controller, or add the path to STANDALONE_ONLY and say why.",
              file=sys.stderr)
        rc = 1

    if a.check:
        if added or changed:
            print("The published Controller is behind SLOP:")
            for rel in added:
                print("   new      %s" % rel)
            for rel in changed:
                print("   changed  %s" % rel)
            return 1
        if rc:
            return rc
        print("Published Controller is in step with SLOP.")
        return 0

    for rel in added + changed:
        s, d = SRC / rel, dst / rel
        d.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(s, d)
        print("   %s %s" % ("added  " if rel in added else "updated", rel))
    if not (added or changed):
        print("Nothing to publish — already in step.")
    else:
        print("Published %d file(s) to %s" % (len(added) + len(changed), dst))
    print("Owned by the standalone repo, left alone: %s"
          % ", ".join(sorted(OWNED_BY_STANDALONE)))
    print("Review and commit in %s" % dst)
    return rc


if __name__ == "__main__":
    sys.exit(main())
