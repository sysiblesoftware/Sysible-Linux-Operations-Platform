"""A published commit must name its source revision and carry attribution.

Both used to ride in tools/publish-app's DEFAULT message, which meant -m
replaced them. A publish with a written-out message therefore produced a commit
that named no platform revision -- breaking a pointer every one of its
predecessors carried -- and no attribution, which this project requires on every
commit it makes. That is exactly what happened publishing SLEP: the message
described 148 commits of work in detail and said nothing about which commit of
the platform it was cut from.

The person writing the message is describing the CHANGE. The provenance is not
theirs to remember, and a publish is the moment it matters most: the target's
diff is a whole-tree replace, so it explains nothing about where it came from.
So the trailers are appended at the publish, beside the commit, where no message
can displace them.

Run: pytest tests/test_a_published_commit_says_where_it_came_from.py
"""
import importlib.util
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TOOL = REPO / "tools" / "publish-app"


def _tool():
    """publish-app has no .py suffix, so it is loaded rather than imported."""
    spec = importlib.util.spec_from_loader(
        "publish_app", importlib.machinery.SourceFileLoader("publish_app", str(TOOL)))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_trailers_name_the_revision_and_the_author():
    t = _tool()._TRAILERS("abc1234")
    joined = "\n".join(t)
    assert "Sysible-Platform-Revision: abc1234" in joined, joined
    assert "Co-Authored-By: Claude Opus 5 <noreply@anthropic.com>" in joined, joined
    assert "Claude-Session: https://claude.ai/code/session_" in joined, joined


def test_they_are_not_inside_the_default_message():
    """The whole fault was that they were. If they live in the default, -m
    silently drops them, and a publish with a hand-written message -- which is
    every publish worth writing a message for -- loses both."""
    src = TOOL.read_text(encoding="utf-8")
    head, _, tail = src.partition("message = args.message or (")
    default, _, rest = tail.partition(")")
    for needle in ("Co-Authored-By", "Claude-Session", "Sysible-Platform-Revision",
                   "at {rev}"):
        assert needle not in default, (
            f"{needle!r} is in the default message, so -m drops it: {default}")


def test_a_passed_message_still_gets_them():
    """Read off the source rather than run a publish: the real thing pushes."""
    src = TOOL.read_text(encoding="utf-8")
    i = src.index("message = args.message or (")
    after = src[i:src.index("if args.check", i)] if "if args.check" in src[i:] else src[i:]
    assert "_TRAILERS(rev)" in after, (
        "nothing appends the trailers after the message is chosen, so a "
        "published commit can still go out without them")
    assert "message.rstrip" in after, \
        "the trailers are joined onto the message without normalising its end"


def test_the_commit_uses_that_assembled_message():
    """A trailer that is assembled and then not passed to git is decoration."""
    src = TOOL.read_text(encoding="utf-8")
    assert '"git", "commit", "-m", message' in src, \
        "the commit no longer uses the assembled message"
