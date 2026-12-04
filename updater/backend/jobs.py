"""Running one update at a time, with a readable log.

An update is `git pull --ff-only` followed by `docker compose up -d --build` — a
long job (a rebuild can take minutes) that the browser must not block on. So it
runs on a worker thread and the console polls; the job's output is streamed into
a bounded in-memory buffer it can tail.

ONE AT A TIME, globally. Two concurrent `compose up --build` runs on the same
host fight over the daemon, the build cache and the container names, and a second
update of the SAME product would race the first one's git pull. A single lock is
both simpler and correct.

Nothing here takes a command from a caller: the argv lists are literals and the
only variable is a directory chosen by apps.py from the allowlist.
"""
from __future__ import annotations

import contextlib
import os
import subprocess
import threading
import time
from pathlib import Path

from . import apps, detached, git, wiring
# Imported under an alias on purpose: `compose` is already a Path
# parameter in half the functions here.
from . import compose as _compose_mod

# Bound the log: a --build pours out a lot, and this lives in memory.
MAX_LOG_LINES = int(os.environ.get("SYSIBLE_UPDATER_MAX_LOG_LINES", "600"))
STEP_TIMEOUT = float(os.environ.get("SYSIBLE_UPDATER_STEP_TIMEOUT", "1800"))

_lock = threading.Lock()
_job: dict | None = None            # the current or most recent job
_job_lock = threading.Lock()


# Which products' jobs would kill the process running them. SLOP's compose
# project owns this container, so anything that recreates it is in this set.
SELF_AFFECTING = {"slop"}

# Products whose update is also the moment to check that the Controller's
# cross-app settings are still true. See wiring.py for why they go stale: they
# are written by install.sh alone, and an update does not re-run it.
#
# `slop` because it is the source of those values; `controller` because it is
# the consumer, and an operator whose Applies are all failing is at least as
# likely to press Update on the Controller as on SLOP.
WIRES_THE_CONTROLLER = {"slop", "controller"}


def current() -> dict | None:
    """The job in flight, or the most recent one.

    A SLOP job runs in a container that outlives this process (see detached.py),
    and after it restarts us there is no in-memory job left to report — so the
    helper is asked. Without this the console loses every self-update the moment
    it succeeds, which is the one outcome it should be able to state.
    """
    with _job_lock:
        j = dict(_job) if _job else None
    if j is None or (j.get("detached") and j.get("state") == "running"):
        fresh = detached.status()
        if fresh is not None:
            _forget_after_detached_pull(fresh)
            fresh["step"] = step_of(fresh.get("log"))
            return fresh
    if j is not None:
        j["step"] = step_of(j.get("log"))
    return j


_forgotten: set[str] = set()


def _forget_after_detached_pull(job: dict) -> None:
    """The helper did the `git pull`, not us, so nothing in THIS process knows the
    checkout moved. Usually moot — the update restarts us and the memo starts
    empty — but a `recreate` that leaves this container alone would otherwise keep
    answering "update available" from a pre-pull memo, right after the operator
    watched the update succeed."""
    if job.get("state") != "succeeded" or job.get("action") is not None:
        return
    root = apps.checkout_dir("slop")
    if root is None or str(root) in _forgotten:
        return
    _forgotten.add(str(root))
    git.forget_remote(root)


# ---- which phase a job is in ------------------------------------------------
# The console shows an update as a sequence, not a log dump, so it needs to know
# where the job has got to. The job announces each phase into its own log with a
# marker, and this reads the last one back.
#
# A MARKER, not a guess at the output. Two reasons it cannot be inferred: a
# self-affecting job runs in a detached helper (see detached.py) whose log is raw
# command output with no argv echo to key off, and docker compose's own wording
# is not ours to depend on. The marker is written by the same code that starts
# the phase, in both paths, and reads fine to a human tailing the log.
STEP_MARK = ">>> step: "
#   pull  — fetching the new code
#   build — `compose up -d --build`: the long one, minutes not seconds
#   act   — a lifecycle action (restart/stop/start/recreate)
STEPS = ("pull", "build", "act")


def mark(step: str) -> str:
    """The log line that announces a phase."""
    return f"{STEP_MARK}{step}"


def step_of(log) -> str:
    """The phase a job's log says it reached, or "" when it has not said.

    Empty is a real answer — a job that has only just started, or one whose log
    was trimmed past its markers — and the console renders that as "starting"
    rather than inventing a phase it cannot see.
    """
    step = ""
    for line in log or ():
        text = str(line).strip()
        if text.startswith(STEP_MARK):
            found = text[len(STEP_MARK):].strip()
            if found in STEPS:
                step = found
    return step


def _set(**fields) -> None:
    with _job_lock:
        if _job is not None:
            _job.update(fields)


def _log(line: str) -> None:
    with _job_lock:
        if _job is None:
            return
        buf = _job["log"]
        buf.append(line.rstrip("\n"))
        if len(buf) > MAX_LOG_LINES:
            del buf[:len(buf) - MAX_LOG_LINES]


def _rev(root: Path) -> str:
    """The checkout's short commit, for stamping into the images it builds.

    A SLOP console is server-rendered, so a stale image and a current one are
    indistinguishable from outside. Empty on anything that is not a git
    checkout, and the console then says "version unknown" rather than claiming
    a build it cannot prove.
    """
    try:
        out = subprocess.run(["git", "-C", str(root), "-c", f"safe.directory={root}",
                              "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=10)
    except Exception:
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


# HOW MUCH BUILD OUTPUT THE CONSOLE SHOWS.
#
# `compose up --build` streams BuildKit's whole log into the job log -- about 150
# lines for this platform's nine services, nearly all of them the word CACHED --
# and the lines that say what is actually happening to the containers arrive at
# the end, under all of it. Reported against the terminal first, and the console
# is the same command writing to a different pane.
#
# --quiet-build drops BuildKit's log and keeps compose's own per-container lines.
# PROBED, never assumed: this image's compose comes from Alpine's
# docker-cli-compose and an older one handed a flag it does not know fails the
# whole command -- which would turn tidier output into an update that cannot run.
#
# Full output on demand: SYSIBLE_BUILD_OUTPUT=full on the updater service.
_QUIET_BUILD: bool | None = None


def _quiet_build_args(cwd: Path) -> list[str]:
    """['--quiet-build'] when this compose has it and nobody asked for the log."""
    global _QUIET_BUILD
    if (os.environ.get("SYSIBLE_BUILD_OUTPUT") or "").strip().lower() in (
            "full", "verbose", "all"):
        return []
    if _QUIET_BUILD is None:
        try:
            out = subprocess.run(
                _compose_mod.normalize(["docker", "compose", "up", "--help"]),
                cwd=str(cwd), capture_output=True, text=True, timeout=30)
            _QUIET_BUILD = "--quiet-build" in ((out.stdout or "") + (out.stderr or ""))
        except Exception:  # noqa: BLE001 - an unanswerable probe is a "no"
            _QUIET_BUILD = False
    return ["--quiet-build"] if _QUIET_BUILD else []


# A QUIET BUILD MUST NOT BE A SILENT ONE.
#
# In a terminal compose redraws a progress block, so an operator can see it
# working. The console has no terminal: compose falls back to plain output, and
# with the build log gone a real (uncached) build writes NOTHING for minutes.
# A log that stops is how an update that is working gets reported as hung, which
# would be a worse screen than the wall this replaces.
#
# So the phase announces itself on a clock while it is quiet. Nothing fires on a
# cached build that finishes inside the interval.
_BUILD_HEARTBEAT_SECONDS = float(os.environ.get("SYSIBLE_BUILD_HEARTBEAT", "20"))


@contextlib.contextmanager
def _heartbeat(label: str, every: float | None = None):
    every = _BUILD_HEARTBEAT_SECONDS if every is None else every
    stop = threading.Event()
    started = time.time()

    def tick():
        while not stop.wait(every):
            secs = int(time.time() - started)
            _log(f"  ... still {label} ({secs // 60}m {secs % 60:02d}s elapsed)")

    t = threading.Thread(target=tick, daemon=True, name="build-heartbeat")
    if every > 0:
        t.start()
    try:
        yield
    finally:
        stop.set()
        if every > 0:
            t.join(timeout=2)


_LAST_OUTPUT: list[str] = []
_LAST_OUTPUT_KEEP = 40


def _looks_like_dns(lines) -> bool:
    """git could not turn the remote's hostname into an address."""
    blob = " ".join(lines).lower()
    return ("could not resolve host" in blob
            or "name or service not known" in blob
            or "temporary failure in name resolution" in blob)


def _run(argv: list[str], cwd: Path) -> int:
    """Run one step, streaming its output into the job log. Returns the exit code."""
    # The argv tables here name `docker compose`; this image may only have the
    # standalone binary. Swapping the prefix at execution keeps the tables
    # literal (see ACTIONS) while still running on either.
    argv = _compose_mod.normalize(argv)
    _log(f"$ {' '.join(argv)}")
    try:
        # git gets the non-prompting environment HERE rather than at the call
        # site. Everything through this helper used to inherit the plain
        # environment, so the status check — which goes through git.py — could
        # not be stopped by a credential prompt while the actual `git pull`
        # could: the one command where it matters most, in a container with no
        # terminal to prompt on.
        #
        # Deciding it here, on argv, rather than asking each caller to pass it:
        # the whole class of bug this sweep kept finding is a wrapper that
        # exists and a call site that does not use it. A second git command
        # added later cannot forget.
        p = subprocess.Popen(argv, cwd=str(cwd), stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, bufsize=1,
                             env=git.git_env() if argv[:1] == ["git"] else None)
    except FileNotFoundError as e:
        _log(f"! {e}")
        return 127
    try:
        assert p.stdout is not None
        _LAST_OUTPUT.clear()
        for line in p.stdout:
            _log(line)
            # Kept so a caller can tell WHICH failure this was. The exit code
            # alone cannot: git answers 128 for a dead credential, a diverged
            # branch and a name that would not resolve alike, and those need
            # three different things done about them.
            _LAST_OUTPUT.append(line)
            del _LAST_OUTPUT[:-_LAST_OUTPUT_KEEP]
        return p.wait(timeout=STEP_TIMEOUT)
    except subprocess.TimeoutExpired:
        p.kill()
        _log(f"! step timed out after {STEP_TIMEOUT:g}s")
        return 124


def _wire_up(key: str, root: Path | None = None) -> None:
    """Carry SLOP's cross-app settings into the Controller's .env. BEFORE the work.

    Before, for three reasons. The values come from SLOP's .env, which a git pull
    cannot change (it is not tracked), so the repair is correct whether or not
    the update that follows succeeds. A `controller` update then picks the new
    values up in the rebuild it was going to do anyway, instead of needing a
    second recreate. And a `slop` update hands itself to a detached helper that
    only has SLOP's own checkout mounted (detached.spawn passes `-v {cwd}:{cwd}`)
    — it cannot see the Controller's .env at all, so after is not an option.

    Never fatal. This is a repair of something that was already broken; a failure
    here must not stop an update the operator asked for.
    """
    try:
        changes, notes = wiring.repair(root)
    except Exception as e:                                   # pragma: no cover
        _log(f"! could not check the Controller's cross-app settings: {e}")
        return
    for note in notes:
        _log(note)
    # A `controller` update is about to recreate it anyway; recreating it twice
    # would be two outages for one change.
    if changes and key != "controller":
        ok, message = wiring.recreate_controller()
        _log(("+ " if ok else "! ") + message)


def _wire_up_detached(key: str, root: Path | None) -> str:
    """_wire_up for the path that has no job log. Returns a sentence, or "".

    `start` hands a SLOP update straight to the detached helper without ever
    creating an in-process job, so `_log` there would either vanish or — worse —
    append to the PREVIOUS job's log and be read as part of it. The repair still
    has to happen on this path (it is the main one: Update next to SLOP on the
    Updates page), so what it did rides back on the message instead.
    """
    try:
        changes, notes = wiring.repair(root)
    except Exception:                                        # pragma: no cover
        return ""
    if not changes:
        # Say nothing when there was nothing to do, which is the normal case.
        # Notes without changes are the "no token in SLOP's .env" warning; that
        # is Apply's problem to report, not this message's.
        return ""
    ok, message = wiring.recreate_controller()
    what = ", ".join(sorted(changes))
    return (f"Also repaired the Controller's wiring to this platform ({what}) — "
            + (message + "." if ok else f"but could NOT recreate it: {message}"))


def _update_one(key: str, root: Path, compose: Path) -> tuple[bool, str]:
    """Pull one checkout forward and rebuild its containers. (ok, message).

    Factored out of _worker so the all-products run executes exactly the same
    steps — a queue that drifted from the single update would be a second code
    path nobody tests.
    """
    if key in WIRES_THE_CONTROLLER:
        _wire_up(key, root)
    _log(mark("pull"))
    # Before the pull, not after it fails: a dead build-time credential makes the
    # pull fail and there is nothing to learn from letting that happen first.
    for key in git.repair_credentials(root):
        _log(f"removed a build-time credential ({key}) from this checkout — it "
             f"was baked in when the host's image was built and expired with "
             f"that build; these repositories are public, so the pull needs none")
    rc = _run(["git", "-C", str(root), "-c", f"safe.directory={root}",
               "pull", "--ff-only"], root)
    # The pull moved HEAD, so whatever was memoised about this checkout's remote
    # describes the world before it. Drop it either way: a failed pull may still
    # have fetched.
    git.forget_remote(root)
    if rc != 0:
        # NAME IT, because this one is not what it looks like. Reported as the
        # update failing with
        #     Could not resolve host: github.com
        # on a host whose own shell answered `getent hosts github.com` fine.
        #
        # Docker does not share /etc/resolv.conf with a container; it COPIES it,
        # once, when the container is CREATED, and that copy never changes --
        # not on a lease renewal, not when the host's file is rewritten, not on
        # a restart of the container. This updater is `restart: unless-stopped`,
        # so it is created at install and never again: if the host's resolver
        # list was wrong or empty in that moment, this container keeps it for
        # good while every shell on the box resolves perfectly.
        #
        # So the useful instruction is to RECREATE this container, not to check
        # the network -- the network is usually fine, which is exactly why the
        # raw git error sent people looking in the wrong place.
        if _looks_like_dns(_LAST_OUTPUT):
            return False, (
                "the update could not resolve the git host from inside this "
                "container. The machine itself may well resolve it fine: Docker "
                "copies /etc/resolv.conf into a container when the container is "
                "CREATED and never refreshes it, and this updater is long-lived, "
                "so it can still be holding a resolver list from install time. "
                "Recreate it to pick up the host's current one — "
                "`docker compose up -d --force-recreate updater` in the SLOP "
                "checkout — then run the update again. If the host itself cannot "
                "resolve the name either, that is a network fault and not this.")
        return False, ("git pull failed — the checkout may have local changes, "
                       "its branch may have diverged, or a credential may be "
                       "configured for a remote that needs none (these "
                       "repositories are public). The job log above has git's "
                       "own words for it.")
    # The integrated profile goes into the .env BEFORE the build, not after:
    # compose reads it there, and without it this very command rebuilds the
    # platform's six services and silently leaves the Controller, SLEP and
    # Connect on the image they already had. See wiring.repair_profile.
    try:
        prof_changes, prof_notes = wiring.repair_profile(root)
    except Exception as e:                                   # pragma: no cover
        prof_changes, prof_notes = {}, [f"! profile repair failed: {e}"]
    for note in prof_notes:
        _log(note)
    if prof_changes:
        _log(mark("profile"))

    # And the other half of that same switch: the overlay that points the gateway
    # at those three as SERVICES. Without it this command recreates the gateway
    # still dialling host.docker.internal, and all three report down on a stack
    # that came up perfectly. See wiring.repair_overlay.
    try:
        ov_changes, ov_notes = wiring.repair_overlay(root)
    except Exception as e:                                   # pragma: no cover
        ov_changes, ov_notes = {}, [f"! overlay repair failed: {e}"]
    for note in ov_notes:
        _log(note)
    if ov_changes:
        _log(mark("overlay"))

    # --build so the image actually picks the new code up; -d so we return.
    #
    # SYSIBLE_SLOP_REV is read by the compose file as a build arg, so each image
    # carries the commit it was built from and every console can show it.
    #
    # An `env` PREFIX rather than an env parameter on _run, for two reasons: the
    # runner's signature is positional and widely stubbed, so growing a keyword
    # there breaks callers that never pass one; and _run echoes the argv it is
    # about to execute, so this way the job log records the exact revision that
    # was stamped instead of leaving it invisible.
    _log(mark("build"))
    quiet = _quiet_build_args(compose)
    with _heartbeat("building images"):
        rc = _run(["env", f"SYSIBLE_SLOP_REV={_rev(root)}",
                   "docker", "compose", "up", "-d", "--build", *quiet], compose)
    if rc != 0:
        # THE ONE TIME THOSE 150 LINES ARE WORTH READING. They were dropped on
        # the way past, so they are produced now, deliberately: "see the log" is
        # useless advice when the log has nothing in it.
        if quiet:
            _log("! the build failed — repeating it with the full log:")
            _run(["env", f"SYSIBLE_SLOP_REV={_rev(root)}",
                  "docker", "compose", "build"], compose)
        return False, "docker compose up --build failed — see the log."
    return True, f"{key} updated and restarted."


def _worker(key: str, root: Path, compose: Path, actor: str) -> None:
    try:
        ok, message = _update_one(key, root, compose)
        _set(state="succeeded" if ok else "failed", finished=time.time(), message=message)
    except Exception as e:                                   # pragma: no cover
        _set(state="failed", finished=time.time(), message=str(e)[:200])
    finally:
        _lock.release()


def _queue_worker(items: list, actor: str) -> None:
    """Update several products, one after another, in this one job.

    One failure does not strand the rest. A host where SLEP's checkout has local
    edits should still get Connect and the Controller updated — stopping at the
    first problem is how "update everything" becomes "update nothing".
    """
    done = []
    try:
        for i, (key, root, compose) in enumerate(items):
            _set(app=key, index=i)
            if key in SELF_AFFECTING:
                # SLOP recreates this very container, so nothing can follow it and
                # nothing here can report the outcome — the detached helper owns
                # the job from this point (see detached.py and current()).
                # The wiring repair happens HERE, while this process still exists
                # and can still see the Controller's checkout.
                _wire_up(key, root)
                started, message = detached.spawn(detached.SCRIPT_UPDATE, compose)
                done.append({"key": key, "ok": bool(started), "message": message})
                _set(done=list(done))
                if started:
                    with _job_lock:
                        globals()["_job"] = None     # current() reads the helper
                return
            try:
                ok, message = _update_one(key, root, compose)
            except Exception as e:                           # pragma: no cover
                ok, message = False, str(e)[:200]
            _log(("+ " if ok else "! ") + message)
            done.append({"key": key, "ok": ok, "message": message})
            _set(done=list(done))
        failed = [d["key"] for d in done if not d["ok"]]
        _set(state="failed" if failed else "succeeded", finished=time.time(),
             message=(f"{len(done) - len(failed)} of {len(done)} updated; "
                      f"{', '.join(failed)} failed — see the log."
                      if failed else
                      f"All {len(done)} updated and restarted."))
    except Exception as e:                                   # pragma: no cover
        _set(state="failed", finished=time.time(), message=str(e)[:200])
    finally:
        _lock.release()


def start(key: str, root: Path, compose: Path, actor: str) -> tuple[bool, str]:
    """Begin an update. Returns (started, message). Refuses while one is running."""
    blocked = _compose_mod.blocked_reason(compose)
    if blocked:
        return False, blocked
    global _job
    # The in-process lock cannot see a detached helper: it lives in another
    # container, and a restart of this one resets the lock while the work carries
    # on. Two `compose up --build` runs on the same project fight over container
    # names, so ask the helper first.
    if detached.running():
        return False, ("An update of slop is already running — wait for it to finish.")
    if not _lock.acquire(blocking=False):
        running = current() or {}
        return False, (f"An update of {running.get('app', 'another product')} is already "
                       "running — wait for it to finish.")
    if key in SELF_AFFECTING:
        # Before the hand-off: see _wire_up. There is no in-process job to log
        # into on this path, so the repair's own notes go to the service log and
        # the fact that it happened rides back on the message the console shows.
        wired = _wire_up_detached(key, apps.checkout_dir(key))
        started, message = detached.spawn(detached.SCRIPT_UPDATE, compose)
        _lock.release()                  # the helper is the lock from here on
        if not started:
            return False, f"could not start the update: {message}"
        with _job_lock:
            _job = None                  # current() reads the helper instead
        return True, ("Updating slop… this service restarts as part of it, so the "
                      "page will drop briefly." + (" " + wired if wired else ""))
    with _job_lock:
        _job = {"app": key, "actor": actor, "state": "running",
                "started": time.time(), "finished": None, "message": "", "log": [],
                "self_update": False}
    threading.Thread(target=_worker, args=(key, root, compose, actor),
                     name=f"update-{key}", daemon=True).start()
    return True, f"Updating {key}…"

def start_many(items: list, actor: str) -> tuple[bool, str]:
    """Begin an update of several products, in the order given.

    One job, not several: the lock allows one at a time, so a client that fired
    them off in parallel would simply get refusals, and one that chained them from
    the browser would strand the rest the moment the tab was closed or reloaded.
    """
    global _job
    if not items:
        return False, "Nothing to update."
    if detached.running():
        return False, "An update of slop is already running — wait for it to finish."
    if not _lock.acquire(blocking=False):
        running = current() or {}
        return False, (f"An update of {running.get('app', 'another product')} is already "
                       "running — wait for it to finish.")
    keys = [k for k, _r, _c in items]
    with _job_lock:
        _job = {"app": keys[0], "actor": actor, "state": "running",
                "started": time.time(), "finished": None, "message": "", "log": [],
                "self_update": False, "queue": keys, "index": 0, "done": []}
    threading.Thread(target=_queue_worker, args=(items, actor),
                     name="update-all", daemon=True).start()
    return True, f"Updating {len(keys)} products…"


# ---- container lifecycle -----------------------------------------------------
# Restart/stop/start, so an operator can recover a wedged service from the GUI
# instead of needing a shell on the host. Same discipline as an update: the
# action is a KEY from this table, never a string from the caller, and the argv
# is a literal. Nothing here interpolates anything a request supplied.
ACTIONS: dict[str, tuple[list[str], str]] = {
    "restart": (["docker", "compose", "restart"], "restarted"),
    "stop":    (["docker", "compose", "stop"], "stopped"),
    "start":   (["docker", "compose", "start"], "started"),
    # Recreate from the images already built — picks up a compose/env change
    # without the minutes a --build costs.
    "recreate": (["docker", "compose", "up", "-d"], "recreated"),
}

# "Recreate".capitalize() + "ing" is "Recreateing", which is what the operator
# was being shown. English drops the silent e, so the progressive form is spelled
# out rather than derived.
_PROGRESSIVE = {"restart": "Restarting", "stop": "Stopping",
                "start": "Starting", "recreate": "Recreating"}


def progressive(action: str) -> str:
    """'Restarting', 'Recreating' — the word a toast says while it happens."""
    return _PROGRESSIVE.get(action, action.capitalize() + "ing")


# Stopping the stack that serves this page would take the console, the gateway
# and this updater down together, leaving no way back except a shell on the host.
# Restart is fine — it comes back on its own.
_NO_STOP = {"slop"}


def action_refusal(key: str, action: str) -> str | None:
    """Why this action is not offered here, or None when it is allowed."""
    if action not in ACTIONS:
        return f"unknown action '{action}'"
    if action == "stop" and key in _NO_STOP:
        return ("stopping SLOP would take down the gateway, this console and the "
                "updater itself — there would be no way back except a shell on the "
                "host. Use Restart, or stop it from the host with 'sysiblectl slop stop'.")
    return None


# Lifecycle actions scoped to ONE service inside a stack, so the Flashback
# section can restart Flashback without restarting the platform. The service
# name is a module key from apps.MODULES — never a string from the caller — and
# `recreate` carries --no-deps so "this service" is literally true: without it,
# `compose up -d flashback` is free to recreate everything flashback depends on,
# which is the whole stack claiming to be one tile.
_SCOPED_EXTRA: dict[str, list[str]] = {"recreate": ["--no-deps"]}

# Modules that CANNOT be stopped from this console, for the same reason SLOP
# itself cannot: the gateway is the platform's only front door and the IdP is
# this page, so stopping either leaves no way to start it again except a shell
# on the host. Restart is fine — both come back on their own.
_MODULE_NO_STOP = {"gateway", "idp"}

# The updater is the service running the argv. `docker compose stop updater`
# would kill the process mid-call, and restart/recreate would do the same and
# leave a job record that never finishes — the exact failure the detached
# hand-off exists to avoid for SLOP-wide actions. One service is not worth a
# second hand-off path: refuse it here and name the command that does work.
_MODULE_NO_ACTIONS = {"updater"}


def module_action_refusal(key: str, module: str, action: str) -> str | None:
    """Why this action is not offered for this module, or None when it is."""
    if action not in ACTIONS:
        return f"unknown action '{action}'"
    if not apps.is_module(key, module):
        return f"'{module}' is not a module of {key}"
    # A product that IS one service. Every product now declares its services, so
    # the Controller, SLEP and Connect each have a card — which is what makes
    # their rows the same shape as the platform's. What they must NOT each grow
    # is a second set of lifecycle buttons: `docker compose restart controller`
    # in a one-service project is the same command the row's own Manage panel
    # already runs, and two sets of buttons that do the same thing is how a
    # console teaches an operator not to trust what it says. The card stays
    # informational; the row acts.
    if len(apps.module_keys(key)) < 2:
        return (f"{key} is a single service, so this is the same command as the "
                f"product's own Restart/Stop/Start/Recreate — use those on the "
                f"{key} row rather than two sets of buttons for one container.")
    if module in _MODULE_NO_ACTIONS:
        return (f"the {module} is the service carrying out this request — acting on it "
                f"from here would kill the call mid-run. Use 'sysiblectl {key} restart' "
                "on the host.")
    if action == "stop" and module in _MODULE_NO_STOP:
        why = ("the gateway is the platform's only front door"
               if module == "gateway" else "the sign-in service serves this console")
        return (f"stopping it would leave no way to start it again from the console — "
                f"{why}. Use Restart, or 'sysiblectl {key} stop' on the host.")
    return None


def module_actions(key: str, module: str) -> list[str]:
    """Which lifecycle actions this module will accept. The GUI renders from
    this rather than re-implementing the rules, so a refusal and a button can
    never disagree."""
    return [a for a in ACTIONS if module_action_refusal(key, module, a) is None]


def start_module_action(key: str, module: str, action: str, compose: Path,
                        actor: str) -> tuple[bool, str]:
    """Begin a lifecycle action on one service of a stack.

    Shares the update lock with everything else here: restarting one service
    during a `compose up --build` of the same project would fight over container
    names. No detached hand-off — unlike a SLOP-wide action, this does not touch
    the updater (acting on the updater is refused above), so the job survives to
    report its own result.
    """
    global _job
    blocked = _compose_mod.blocked_reason(compose)
    if blocked:
        return False, blocked
    refusal = module_action_refusal(key, module, action)
    if refusal:
        return False, refusal
    argv, verb = ACTIONS[action]
    argv = list(argv) + _SCOPED_EXTRA.get(action, []) + [module]
    if detached.running():
        return False, f"An update of {key} is already running — wait for it to finish."
    if not _lock.acquire(blocking=False):
        running = current() or {}
        return False, (f"An update of {running.get('app', 'another product')} is already "
                       "running — wait for it to finish.")
    with _job_lock:
        _job = {"app": key, "module": module, "actor": actor, "state": "running",
                "action": action, "started": time.time(), "finished": None,
                "message": "", "log": [], "self_update": False}
    threading.Thread(target=_action_worker, args=(key, compose, argv, verb, module),
                     name=f"{action}-{key}-{module}", daemon=True).start()
    return True, f"{progressive(action)} {module}…"


def _action_worker(key: str, compose: Path, argv: list[str], verb: str,
                   module: str | None = None) -> None:
    subject = module or key
    try:
        _log(mark("act"))
        rc = _run(argv, compose)
        if rc != 0:
            _set(state="failed", finished=time.time(),
                 message=f"{' '.join(argv[:3])} failed — see the log.")
            return
        _set(state="succeeded", finished=time.time(), message=f"{subject} {verb}.")
    except Exception as e:                                   # pragma: no cover
        _set(state="failed", finished=time.time(), message=str(e)[:200])
    finally:
        _lock.release()


def start_action(key: str, action: str, compose: Path, actor: str) -> tuple[bool, str]:
    """Begin a lifecycle action. Shares the update lock: a restart during a
    `compose up --build` of the same stack would fight over container names."""
    global _job
    blocked = _compose_mod.blocked_reason(compose)
    if blocked:
        return False, blocked
    refusal = action_refusal(key, action)
    if refusal:
        return False, refusal
    argv, verb = ACTIONS[action]
    # The same repair the UPDATE path does, for the same reason. Without
    # COMPOSE_PROFILES in SLOP's .env, `docker compose restart` restarts the
    # platform's own services and silently leaves the Controller, SLEP and
    # Connect alone -- they are profile-gated, and compose does not mention
    # services it is not considering. "Restart everything" has to mean
    # everything, so the profile is put back before the verb runs rather than
    # only when somebody happens to update.
    if key in SELF_AFFECTING and action in ("restart", "start", "recreate"):
        wiring.repair_profile()
        # Both halves, for the same reason. A `recreate` from the GUI is the one
        # verb that replaces the gateway container, so it is also the one that
        # can leave it dialling the host if the overlay is not in the .env.
        wiring.repair_overlay()
    if detached.running():
        return False, "An update of slop is already running — wait for it to finish."
    if not _lock.acquire(blocking=False):
        running = current() or {}
        return False, (f"An update of {running.get('app', 'another product')} is already "
                       "running — wait for it to finish.")
    # Restarting or recreating SLOP takes this container down with it, exactly as
    # an update does: `compose restart` stops every service in the project, and
    # the client asking for it is inside one of them. Same hand-off.
    if key in SELF_AFFECTING:
        script = detached.SCRIPT_ACTIONS.get(action)
        if script is None:                                   # pragma: no cover
            _lock.release()
            return False, f"'{action}' cannot be run on slop from here."
        started, message = detached.spawn(script, compose, action)
        _lock.release()
        if not started:
            return False, f"could not start {action}: {message}"
        with _job_lock:
            _job = None
        return True, (f"{progressive(action)} slop… this service restarts as part "
                      "of it, so the page will drop briefly.")
    with _job_lock:
        _job = {"app": key, "actor": actor, "state": "running", "action": action,
                "started": time.time(), "finished": None, "message": "", "log": [],
                "self_update": False}
    threading.Thread(target=_action_worker, args=(key, compose, argv, verb),
                     name=f"{action}-{key}", daemon=True).start()
    return True, f"{progressive(action)} {key}…"

def services(compose: Path) -> list[dict]:
    """Per-service state for one stack, so the console can show what is actually
    running rather than just offering buttons. Read-only and short-timeout: this
    is on the page-load path, so a slow daemon must degrade to an empty list, not
    hang Administration."""
    import json as _json
    # ASK ABOUT THE PROFILE-GATED SERVICES TOO. The Controller, SLEP and Connect
    # are declared `profiles: ["integrated"]`, and compose does not consider a
    # service whose profile is inactive -- not for `up`, and not for `ps` either.
    # So this read listed six of nine services and the page reported the three
    # missing ones as "No container -- docker compose ps does not list the
    # controller service", which is literally true and completely wrong: the
    # containers were up and the operator was working in SLEP at the time.
    #
    # Demonstrated on compose v5.7.1 with a two-service file, one gated:
    #   docker compose config --services                     -> always
    #   COMPOSE_PROFILES=integrated docker compose config -s  -> always, gated
    #
    # `ps` has no --profile flag, so this goes through the environment. Merged
    # with whatever is inherited rather than replacing it, so an operator's own
    # COMPOSE_PROFILES is not dropped by a status read. The literal profile name
    # is used rather than the "*" wildcard: the wildcard needs a newer compose,
    # and on an older one it would silently read as a profile nobody declared --
    # i.e. exactly the bug this is fixing, back again and harder to see.
    env = dict(os.environ)
    have = [x.strip() for x in (env.get("COMPOSE_PROFILES") or "").split(",") if x.strip()]
    if wiring.INTEGRATED_PROFILE not in have:
        have.append(wiring.INTEGRATED_PROFILE)
    env["COMPOSE_PROFILES"] = ",".join(have)
    try:
        p = subprocess.run(_compose_mod.normalize(
                               ["docker", "compose", "ps", "--all", "--format", "json"]),
                           cwd=str(compose), capture_output=True, text=True, timeout=15,
                           env=env)
    except Exception:
        return []
    if p.returncode != 0:
        return []
    rows = []
    # compose emits either one JSON array or one object per line, by version.
    raw = (p.stdout or "").strip()
    try:
        parsed = _json.loads(raw)
        items = parsed if isinstance(parsed, list) else [parsed]
    except Exception:
        items = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                items.append(_json.loads(line))
            except Exception:
                continue
    for it in items:
        if not isinstance(it, dict):
            continue
        rows.append({
            "service": it.get("Service") or it.get("Name") or "",
            "name": it.get("Name") or "",
            "state": (it.get("State") or "").lower(),
            "status": it.get("Status") or "",
            "health": (it.get("Health") or "").lower(),
        })
    rows.sort(key=lambda r: r["service"])
    return rows
