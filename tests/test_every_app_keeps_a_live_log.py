"""Every SLOP app keeps a live log, and they all keep it the same way.

    "There are no live logs that I have in the other apps."

That was true. The Controller had a service log and SLEP had per-run logs;
Baseline, Flashback, Connect and the Visualizer wrote to stdout, which in a
container means `docker logs` — reachable with a shell on the box and from
nowhere in the product. It mattered the week Baseline reported "could not run"
on nine hosts: the verdict was on screen and not one word of what Baseline had
actually asked the Controller.

Four apps now keep the last few thousand lines in memory and serve them at
GET /api/logs. `backend/applog.py` is the same file in all four, copied the way
`build_info.py` already is — these trees are vendored into separate
repositories and cannot import from each other. A copy is only safe while it
stays a copy, which is what the identity test below is for.

The redaction matters as much as the log: a log is the one place a credential
gets pasted by accident, in a stack trace, a retried URL or a debug line
somebody left in.
"""
import hashlib
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Every app that keeps a ring. The Controller is NOT here: it has a real service
# log on disk and exposes it at /api/controller-log, which predates this.
RING_APPS = {
    "baseline": ROOT / "baseline" / "backend",
    "flashback": ROOT / "flashback" / "backend",
    "visualizer": ROOT / "visualizer" / "backend",
    "connect": ROOT / "apps" / "connect" / "backend",
}


def _applog(app: str) -> Path:
    return RING_APPS[app] / "applog.py"


def test_every_app_has_the_module():
    for app, d in RING_APPS.items():
        assert _applog(app).is_file(), f"{app} keeps no live log"


def test_every_copy_is_byte_identical():
    """A copy is only safe while it stays a copy.

    `build_info.py` is already duplicated this way across these trees for the
    same reason: each is vendored into its own repository and there is no shared
    package to import from. The failure mode is a redaction fixed in one app and
    not the other three, which is exactly the kind of bug that is invisible
    until a secret is already in a log somebody pasted into a ticket."""
    digests = {}
    for app in RING_APPS:
        digests.setdefault(
            hashlib.sha256(_applog(app).read_bytes()).hexdigest(), []).append(app)
    assert len(digests) == 1, (
        "applog.py has drifted between apps: "
        + "; ".join(f"{len(v)} copy/copies in {sorted(v)}" for v in digests.values()))


def test_every_app_installs_the_ring_at_import_not_at_startup():
    """uvicorn replaces the logging handlers when it starts. Installed from a
    startup hook, the ring attaches to loggers that are about to be thrown away
    and the log comes back empty for ever — a feature that looks present and
    reports nothing, which is worse than its absence."""
    for app, d in RING_APPS.items():
        src = (d / "app.py").read_text(encoding="utf-8")
        assert "applog.install(" in src, f"{app} never installs the ring"
        call = src.index("applog.install(")
        startup = src.find("def _startup")
        if startup != -1:
            assert call < startup, (
                f"{app} installs the ring inside or after its startup hook")


def test_every_app_serves_it_under_the_same_path():
    """One path, so the Visualizer's Logs view needs no per-app special case —
    and so does anybody with curl."""
    for app, d in RING_APPS.items():
        src = (d / "app.py").read_text(encoding="utf-8")
        assert '"/api/logs"' in src, f"{app} does not serve /api/logs"


def test_every_app_serves_the_ring_statistics_with_it():
    """held/capacity/since/full. Without them a console cannot say "an empty log
    here is not the same as a quiet service", which is the one thing an
    in-memory log has to say about itself."""
    for app, d in RING_APPS.items():
        src = (d / "app.py").read_text(encoding="utf-8")
        assert "applog.stats()" in src, f"{app} serves no ring statistics"
        assert "applog.tail(" in src, f"{app} serves no log body"


def test_the_ring_redacts_this_processs_own_secrets():
    """Read from the canonical copy, which the identity test above guarantees is
    every copy."""
    src = _applog("baseline").read_text(encoding="utf-8")
    assert "def _redact(" in src
    # Short values are NOT redacted: a 4-character secret matches everywhere and
    # would black out ordinary words, which makes the log unreadable and teaches
    # people to ignore the redaction.
    assert re.search(r"len\(\s*\w+\s*\)\s*(>=|>)\s*1[0-9]", src), src


def test_the_ring_cannot_take_the_service_down():
    """A logging handler that raises takes out whatever was being logged — which
    in a FastAPI route is the request. Nothing here is worth a 500."""
    src = _applog("baseline").read_text(encoding="utf-8")
    assert "except Exception" in src, src


def test_the_ring_size_is_configurable():
    src = _applog("baseline").read_text(encoding="utf-8")
    assert "SYSIBLE_LOG_RING" in src


def test_the_visualizer_can_read_all_of_them():
    """The platform's log console. Baseline and Flashback got a Logs view of
    their own as well, but Connect's audit trail is already read from here
    rather than from inside Connect, so its log is too — one console that reads
    every app, which is what this one is for."""
    src = (ROOT / "visualizer" / "backend" / "sources.py").read_text(encoding="utf-8")
    m = re.search(r"LOG_APPS\s*=\s*\(([^)]*)\)", src)
    assert m, "the Visualizer no longer declares which apps have logs"
    declared = set(re.findall(r'"([a-z]+)"', m.group(1)))
    for app in RING_APPS:
        if app == "visualizer":
            continue   # itself: in log_sources(), not in the per-tab app list
        assert app in declared, f"the Visualizer cannot read {app}'s log"
    assert "controller" in declared and "slep" in declared, declared
