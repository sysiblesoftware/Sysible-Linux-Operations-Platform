"""A button that calls no route still has to do something when pressed.

test_every_button_calls_a_route_that_exists covers the buttons that fetch: it
found the Host Enrollment screen asking for /api/names/server-hosts, which the
Controller BFF did not serve. But most buttons in these apps never touch the
network. They open a modal, switch a tab, toggle a panel, copy a value. Nothing
was checking those at all, and they fail the same silent way: the operator
presses it, nothing happens, and no log anywhere records a thing.

So this is the other half of that census. Three failure modes are tractable
from the source:

  * A <button> with no onClick that is not a form's submit button. It is inert
    the moment it renders.
  * An onClick that is an empty or stubbed function.
  * A navigation target that nothing consumes -- setTab('x') where no branch
    ever compares against 'x'. That is the exact client-side analogue of the
    dead route, and the reason this file exists.

WHAT IT DELIBERATELY DOES NOT CLAIM. A handler that runs, sets state, and
changes nothing a human can see is beyond a source scan; so is one that calls a
function defined in another module. This checks that every button is WIRED, not
that the wiring produces the right result.

THE PARSE IS BRACE-AWARE, and it has to be. A line-based scan of these files
sees 355 of the 518 button tags, because 163 of them wrap their attributes
across lines -- and the first measurement made from one reported "4 buttons
without a handler" when the real number is 7. Three buttons went unexamined and
the count read like a finished answer. A regex over physical lines cannot read
JSX, exactly as it could not read shell continuations in the vendor hook.
"""
import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
APPS = ROOT / "apps"

# setModal({...}) and setTab(k) are computed from data the component already
# holds -- a row being mapped, a key from a tab list. The list IS the definition
# of the valid set, the same way the vendor hook's Tier B table defines its own
# tools, so there is nothing to cross-check. Only literals can be censused.
NAV_SETTERS = ("Tab", "View", "Modal", "Panel", "Screen", "Section")


def _jsx_files():
    return [f for f in sorted(APPS.rglob("*.jsx")) if "node_modules" not in str(f)]


def _opening_tags(text, name):
    """(line, tag_text) for each opening <name ...> tag, braces respected.

    JSX attribute values are expressions, so `>` appears inside them freely --
    `onClick={() => x > 1 && go()}` would end the tag early for any scan that
    looks for the first `>`. Brace depth is tracked so the tag ends at the `>`
    that actually closes it.
    """
    out = []
    for m in re.finditer(r"<%s\b" % name, text):
        depth, i = 0, m.end()
        while i < len(text):
            c = text[i]
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
            elif c == ">" and depth == 0:
                break
            i += 1
        out.append((text[: m.start()].count("\n") + 1, text[m.start(): i + 1]))
    return out


def _form_spans(text):
    """(start_line, end_line, declares_onSubmit) for each <form> in the file.

    SPANS, NOT "THE NEAREST <form> ABOVE". The first version of this took the
    closest preceding <form> and asked whether it had an onSubmit -- which
    treats every button after a form as being inside it, including ones well
    past its </form>. A mutation adding a genuinely inert button below a healthy
    form passed cleanly, because the closed form vouched for it.
    """
    lines = text.splitlines()
    spans = []
    for ln, tag in _opening_tags(text, "form"):
        rest = "\n".join(lines[ln - 1:])
        close = rest.find("</form>")
        end = ln + (rest[:close].count("\n") if close != -1 else len(lines))
        head = "\n".join(lines[ln - 1: ln + 4])
        spans.append((ln, end, "onSubmit" in head))
    return spans


def _buttons():
    found = []
    for f in _jsx_files():
        text = f.read_text(encoding="utf-8", errors="replace")
        spans = _form_spans(text)
        for ln, tag in _opening_tags(text, "button"):
            submits = any(a <= ln <= b and has for a, b, has in spans)
            found.append({
                "file": str(f.relative_to(ROOT)),
                "line": ln,
                "tag": " ".join(tag.split()),
                "onclick": "onClick" in tag,
                "in_submitting_form": submits,
            })
    return found


def test_the_button_scan_actually_finds_buttons():
    """Guards everything below. A parse that finds nothing passes everything.

    Pinned well under the real count so that moving a view does not fail the
    suite, and well above zero so that a broken parse does.
    """
    buttons = _buttons()
    assert len(buttons) > 300, (
        "only %d <button> tags parsed across %d .jsx files — the scan is broken, "
        "not the apps" % (len(buttons), len(_jsx_files())))


def test_every_button_is_wired_to_something():
    """onClick, or a submit button in a form that handles submission.

    A third case exists in principle -- a button deliberately inert, e.g. a
    label styled as a button -- and there are none today. If one is ever added,
    give it an explicit type="button" and a comment, and widen this test
    deliberately rather than loosening it.
    """
    inert = [b for b in _buttons()
             if not b["onclick"] and not b["in_submitting_form"]]
    assert not inert, (
        "these buttons have no onClick and are not the submit button of a form "
        "with an onSubmit, so pressing them does nothing at all:\n%s"
        % "\n".join("  %s:%s  %s" % (b["file"], b["line"], b["tag"][:100])
                    for b in inert))


def test_a_form_with_a_submit_button_actually_handles_submit():
    """Otherwise the browser navigates and the button reads as broken.

    A <button type="submit"> inside a <form> with no onSubmit reloads the page.
    The click appears to do nothing, or worse, throws the operator back to a
    fresh form with their input gone.
    """
    orphans = []
    for f in _jsx_files():
        text = f.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        for ln, tag in _opening_tags(text, "form"):
            head = "\n".join(lines[ln - 1: ln + 4])
            if "onSubmit" in head:
                continue
            # Does this form contain a submit button? Look at its own extent,
            # bounded by the next </form>.
            rest = "\n".join(lines[ln - 1:])
            end = rest.find("</form>")
            body = rest[:end] if end != -1 else rest
            if re.search(r'type=["\']submit["\']', body):
                orphans.append("  %s:%s" % (f.relative_to(ROOT), ln))
    assert not orphans, (
        "these forms contain a submit button but declare no onSubmit, so "
        "pressing it reloads the page instead of doing the thing:\n%s"
        % "\n".join(orphans))


def test_no_handler_is_an_empty_stub():
    stubs = []
    pat = re.compile(
        r"onClick=\{\s*(?:async\s*)?\(\s*\)\s*=>\s*"
        r"(?:\{\s*\}|null|undefined|void\s+0)\s*\}")
    for f in _jsx_files():
        text = f.read_text(encoding="utf-8", errors="replace")
        for m in pat.finditer(text):
            stubs.append("  %s:%d  %s" % (f.relative_to(ROOT),
                                          text[: m.start()].count("\n") + 1,
                                          m.group(0)))
    assert not stubs, (
        "these handlers are wired to nothing — the button renders, responds to "
        "the click, and does nothing:\n%s" % "\n".join(stubs))


def _literal_nav_targets():
    out = []
    pat = re.compile(r"\bset(%s)\(\s*'([^']*)'\s*\)" % "|".join(NAV_SETTERS))
    for f in _jsx_files():
        text = f.read_text(encoding="utf-8", errors="replace")
        for m in pat.finditer(text):
            out.append({
                "file": f,
                "line": text[: m.start()].count("\n") + 1,
                "setter": m.group(1),
                "value": m.group(2),
            })
    return out


def test_there_are_literal_navigation_targets_to_check():
    assert _literal_nav_targets(), (
        "no literal setTab/setView/setModal calls found — the scan is broken, "
        "or the navigation idiom changed and this census is now checking nothing")


@pytest.mark.parametrize(
    "target", _literal_nav_targets(),
    ids=["%s:%s:%s" % (t["file"].name, t["setter"], t["value"])
         for t in _literal_nav_targets()])
def test_every_navigation_target_is_consumed(target):
    """THE CLIENT-SIDE DEAD ROUTE.

    setModal('bastionprep') with nothing rendering for 'bastionprep' is the
    same defect as a button calling a path the server does not serve: the click
    registers, the state changes, and the screen does not. There is no 404 to
    notice, so it can only be found by reading both ends -- which is what
    /api/names/server-hosts needed too.
    """
    text = target["file"].read_text(encoding="utf-8", errors="replace")
    state = target["setter"].lower()
    value = re.escape(target["value"])

    # Either the state is compared against the value, or the value is used as a
    # key into a lookup. Both are real ways to consume it.
    consumed = re.search(
        r"\b%s\s*===?\s*'%s'|'%s'\s*===?\s*\b%s\b|\[\s*'%s'\s*\]|'%s'\s*:"
        % (state, value, value, state, value, value), text)

    assert consumed, (
        "set%s('%s') is called at %s:%d and nothing in that file ever compares "
        "%s against '%s' or looks it up — the button changes state and the "
        "screen never changes. No error, no log, nothing to notice."
        % (target["setter"], target["value"],
           target["file"].relative_to(ROOT), target["line"],
           state, target["value"]))
