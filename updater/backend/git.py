"""Reading a checkout's update state, and pulling it forward.

Every git invocation here is an argv list against a directory this process chose
(see apps.py) — never a string a caller supplied, and never through a shell.

`ls-remote` rather than `fetch` for the CHECK, deliberately: fetch writes refs
into the live deployment repo, which collides with the pull an update performs
and, if it is killed mid-way (timeout, container stop), strands *.lock files
under .git/refs that break every later ref update. A read-only remote query
cannot do either, so the periodic check is safe to run as often as the console
asks for it.
"""
from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path

REMOTE_TIMEOUT = float(os.environ.get("SYSIBLE_UPDATER_REMOTE_TIMEOUT", "12"))
LOCAL_TIMEOUT = float(os.environ.get("SYSIBLE_UPDATER_LOCAL_TIMEOUT", "10"))

# The remote query is the expensive half of a status check — a network round-trip
# per product — and GET /api/status runs one for EVERY product. Administration's
# header pill polls that endpoint on every page it renders, so simply browsing the
# console meant four ls-remote calls to GitHub each time, and an unreachable remote
# stalled every admin page for REMOTE_TIMEOUT per product. A release does not
# appear more than once every few minutes, so remember the answer briefly. Set the
# TTL to 0 to disable; the console's "Check now" always asks for a fresh one, so a
# cached answer is never the only answer available.
REMOTE_TTL = float(os.environ.get("SYSIBLE_UPDATER_REMOTE_TTL", "300"))
# Failures expire sooner: a remote that was down is usually back long before a
# release lands, and caching the failure for the full TTL would keep showing
# "couldn't check" after the network came back.
REMOTE_FAIL_TTL = float(os.environ.get("SYSIBLE_UPDATER_REMOTE_FAIL_TTL", "30"))

_remote_cache: dict[tuple[str, str, str], tuple[float, str | None, str | None]] = {}
_remote_lock = threading.Lock()


def _ls_remote(root: Path, remote: str, rbranch: str,
               fresh: bool = False) -> tuple[str | None, str | None]:
    """(sha, error) for the upstream tip, memoised for REMOTE_TTL.

    `fresh` skips the cache (and refills it) — that is what the console's explicit
    re-check asks for, so a cached answer never becomes the only answer.
    """
    key = (str(root), remote, rbranch)
    now = time.monotonic()
    if not fresh:
        with _remote_lock:
            hit = _remote_cache.get(key)
        if hit:
            at, sha, err = hit
            ttl = REMOTE_TTL if err is None else REMOTE_FAIL_TTL
            if ttl > 0 and now - at < ttl:
                return sha, err
    ls = _git(root, "ls-remote", remote, rbranch, timeout=REMOTE_TIMEOUT)
    if ls.returncode != 0:
        # Surface git's ACTUAL complaint (auth, unknown host, TLS, proxy) —
        # "network or auth" tells an operator nothing they can fix.
        detail = " ".join((ls.stderr or ls.stdout or "").split())[:200]
        if detail and "could not read Username" in detail:
            # Not an unreachable remote: git had a credential configured, the
            # server rejected it, and there was no terminal to ask on. The
            # cause so far has always been actions/checkout's Authorization
            # header shipped inside .git/config.
            detail = ("a stale credential is configured for this remote - run: "
                      "git config --file <checkout>/.git/config "
                      "--remove-section 'http.https://github.com/'")
        err = f"git ls-remote {remote} {rbranch} failed" + (f": {detail}" if detail else "")
        result = (None, err)
    else:
        sha = (ls.stdout.split() or [""])[0].strip()
        result = (sha, None) if sha else (None, "the upstream branch does not exist on the remote")
    with _remote_lock:
        _remote_cache[key] = (now, result[0], result[1])
    return result


def forget_remote(root: Path) -> None:
    """Drop cached remote state for one checkout — called after a pull, so the
    next status reflects what was just fetched rather than a pre-pull answer."""
    with _remote_lock:
        for key in [k for k in _remote_cache if k[0] == str(root)]:
            del _remote_cache[key]


# git must FAIL on a missing credential, never ask for one.
#
# This call captures stdout and stderr, so it cannot hang the way an interactive
# `sysiblectl update` can -- git's prompt goes to /dev/tty, which capture does not
# hold. But without this the console reported
#     git ls-remote origin main failed: fatal: could not read Username for
#     'https://github.com': No such device or address
# which reads like a broken remote and is really "git wanted a credential and had
# no terminal to ask on". The ISO shipped actions/checkout's Authorization header
# inside .git/config, so every ls-remote sent a dead token and GitHub answered 401
# -- on a PUBLIC repo, because git does not fall back to anonymous once an
# Authorization header is configured.
def git_env() -> dict:
    """The environment every git call runs under, built FRESH each time.

    This was a module-level dict built from os.environ at import. That is a
    snapshot: anything the process sets afterwards — PATH above all, but also
    proxy settings, SSH configuration and SLOP's own variables — was missing
    from it. For the status check it happened not to matter, because nothing
    changed those after import in practice. Handing the same stale dict to the
    actual `git pull` is a different matter: a stale PATH means a different git,
    or none.

    Found by this change breaking nine tests that set PATH to a sandbox after
    importing this module. They were right to break: the snapshot really would
    have replaced an operator's environment with whatever it looked like when
    the updater first imported a module.
    """
    return {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "",
        "SSH_ASKPASS": "",
        "GIT_SSH_COMMAND": os.environ.get(
            "GIT_SSH_COMMAND",
            "ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new"),
    }


# The UPDATE path uses the same environment. jobs.py streams the pull through
# its own Popen so it can log each line, which meant it inherited the plain
# environment and none of the protection above: the status check could not be
# stopped by a credential prompt and the actual pull could. Shared rather than
# copied, so the two cannot drift.
GIT_ENV = git_env          # callable: build it fresh at the point of use


def repair_credentials(root: Path) -> list[str]:
    """Remove a build-time credential from a checkout. Returns the keys removed.

    A tree cut by actions/checkout keeps the CI job's token in .git/config as
        [http "https://github.com/"]
            extraheader = AUTHORIZATION: basic <base64>
    and that token died with the job. git will not fall back to anonymous while
    an Authorization header is configured, so every pull on a host installed
    from such an image authenticates against a PUBLIC repository with a dead
    credential and is refused — then asks for a username, on a container with no
    terminal to ask on.

    status() already DIAGNOSES this and prints the command to fix it by hand.
    That was the right first step and it is not enough: the updater runs inside
    a container, so acting on that advice means working out which checkout is
    meant and getting a shell in there. sysiblectl repairs it automatically now;
    the Administration button has to as well, or the CLI heals a host and the UI
    tells the operator to go and do it themselves.

    Only an AUTHORIZATION extraheader is touched — that exact shape is CI
    residue, not something an operator writes. A credential helper, a token in a
    remote URL and any other header are left exactly as they are.
    """
    names = _git(root, "config", "--local", "--name-only",
                 "--get-regexp", r"^http\..*\.extraheader$")
    removed: list[str] = []
    if names.returncode != 0:
        return removed
    for key in names.stdout.split():
        got = _git(root, "config", "--local", "--get-all", key)
        if got.returncode == 0 and got.stdout.lstrip().upper().startswith("AUTHORIZATION:"):
            if _git(root, "config", "--local", "--unset-all", key).returncode == 0:
                removed.append(key)
    if removed:
        forget_remote(root)      # the cached failure described the old state
    return removed


def _git(root: Path, *args: str, timeout: float | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(root), "-c", f"safe.directory={root}", *args],
        capture_output=True, text=True, timeout=timeout or LOCAL_TIMEOUT,
        env=git_env())


def _short(sha: str) -> str:
    return (sha or "")[:7]


def status(root: Path, fresh: bool = False) -> dict:
    """{checked, available, current, latest, branch, reason} for one checkout.

    Never raises: a checkout we cannot read is reported with a reason the
    operator can act on, because "couldn't check" and "up to date" must never
    look the same on screen.

    `fresh` forces the remote query instead of taking the memoised answer.
    """
    try:
        head = _git(root, "rev-parse", "HEAD")
        if head.returncode != 0:
            return {"checked": False, "reason": "not a readable git checkout"}
        cur = head.stdout.strip()
        branch = _git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        up = _git(root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}").stdout.strip()
        if not up or "/" not in up:
            return {"checked": False, "reason": "no upstream branch is configured",
                    "current": _short(cur), "branch": branch}
        remote, rbranch = up.split("/", 1)
        latest, error = _ls_remote(root, remote, rbranch, fresh=fresh)
        if error:
            return {"checked": False, "current": _short(cur), "branch": branch,
                    "reason": error}
        return {"checked": True, "available": _behind(root, latest, cur),
                "current": _short(cur), "latest": _short(latest), "branch": branch}
    except subprocess.TimeoutExpired:
        return {"checked": False, "reason": f"the remote did not answer within {REMOTE_TIMEOUT:g}s"}
    except Exception as e:                                   # pragma: no cover
        return {"checked": False, "reason": str(e)[:160]}


def _behind(root: Path, latest: str, cur: str) -> bool:
    """Is there actually something to pull?

    `latest != cur` is not that question. It is true whenever the two differ for
    ANY reason — including a checkout that is AHEAD of its remote, or on a line of
    history the remote does not have. Those report "update available" forever
    while `git pull` correctly answers "Already up to date", which is precisely
    the contradiction an operator cannot resolve from the console.

    So ask git: is the remote tip already an ancestor of what we have? If the
    object is unknown here we have never fetched it, which does mean we are
    behind.
    """
    if not latest or latest == cur:
        return False
    r = _git(root, "merge-base", "--is-ancestor", latest, "HEAD")
    if r.returncode == 0:
        return False          # we already contain it: up to date, or ahead of it
    if r.returncode == 1:
        return True           # a real divergence, or genuinely behind
    return True               # unknown object — never fetched, so behind


def dirty(root: Path) -> bool:
    """True when the checkout has local modifications to TRACKED files.

    Untracked files are deliberately not counted. A pull cannot lose one: git
    either leaves it alone, or refuses the merge naming the exact file that would
    be overwritten and changes nothing. Counting them blocked updates on files
    this platform generates itself — SLOP's installer writes deploy/.env into
    every app's compose dir, so an app that did not gitignore it could never be
    updated again from the day it was installed, and the fix for that (a
    .gitignore) could only arrive through the update it was blocking.
    """
    r = _git(root, "status", "--porcelain", "--untracked-files=no")
    return r.returncode == 0 and bool(r.stdout.strip())
