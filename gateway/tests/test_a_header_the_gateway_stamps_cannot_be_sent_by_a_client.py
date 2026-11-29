"""A header the gateway STAMPS must be one the gateway STRIPS.

The gateway is the only thing that may assert who you are. Each gated route
drops inbound X-Sysible-* and then re-adds them from the IdP's answer, so a
browser cannot tell an app "I am root with the admin role" by setting a header.

THE PROPERTY, AND WHY IT IS DERIVED RATHER THAN LISTED. test_caddyfile.py
already checks that three named headers are stripped. That catches somebody
deleting a strip. It does NOT catch the other direction, which is the one that
actually happens: a new identity header is STAMPED by a later edit (say
X-Sysible-Org, once orgs exist) and nobody adds it to the strip list. Every
existing test still passes, and that header is forgeable by any browser.

So nothing here is hardcoded. The stamped set is read out of the Caddyfile --
what the gateway sets itself, plus what forward_auth copies from the IdP -- and
every member of it must be stripped on the way in, in every route that gates on
forward_auth. Add a stamped header and forget the strip, and this fails.

This is the same bug shape that has come up repeatedly in this codebase: one
place reaches the right conclusion and writes it down, a sibling place does not
have it, and every per-component test passes because each is self-consistent.
"""
import pathlib
import re

import pytest

CADDYFILE = pathlib.Path(__file__).resolve().parents[1] / "Caddyfile"


def _code():
    """The Caddyfile with comment lines removed.

    The comments here NAME every header involved, at length, so a plain
    substring scan over the file cannot tell a directive from the prose that
    explains it -- a mistake already made and fixed elsewhere in this suite.
    """
    return "\n".join(l for l in CADDYFILE.read_text().splitlines()
                     if not l.strip().startswith("#"))


def _blocks_with(text, needle):
    """Every brace-balanced block whose body contains `needle`.

    Written brace-aware rather than by line ranges because the property is
    per-route: a NEW route that gates on forward_auth but strips nothing is
    exactly the hole this is looking for, and a whole-file scan would not see
    it -- the other routes' strips would satisfy it.
    """
    out = []
    for i, ch in enumerate(text):
        if ch != "{":
            continue
        depth, j = 0, i
        while j < len(text):
            if text[j] == "{":
                depth += 1
            elif text[j] == "}":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        body = text[i:j + 1]
        if needle in body:
            out.append(body)
    return out


def stamped():
    """Identity headers the gateway puts on a request to an app."""
    text = _code()
    found = set()
    # set by the gateway itself
    for m in re.finditer(r"(?:request_header|header_up)\s+(X-Sysible-[A-Za-z-]+)", text):
        found.add(m.group(1))
    # taken from the IdP's answer and copied onto the request
    for m in re.finditer(r"copy_headers\s+([^\n{]+)", text):
        for tok in m.group(1).split():
            if tok.startswith("X-Sysible-"):
                found.add(tok)
    return found


def stripped():
    """Identity headers the gateway removes from the inbound request."""
    return set(re.findall(r"request_header\s+-(X-Sysible-[A-Za-z-]+)", _code()))


def test_there_is_something_to_check():
    """A guard on the guard: if the parse ever returns nothing, every
    assertion below passes vacuously and this file becomes decoration."""
    assert stamped(), "no stamped identity headers found — did the Caddyfile move?"
    assert stripped(), "no stripped identity headers found — the parse is broken"


def test_every_stamped_header_is_also_stripped():
    missing = sorted(stamped() - stripped())
    assert not missing, (
        "the gateway stamps these headers but never strips the client's own "
        "copy, so a browser can assert them to an app directly: %s" % missing
    )


@pytest.mark.parametrize("header", sorted(stamped()))
def test_each_gated_route_strips_it(header):
    """Per route, not per file. A route that gates on forward_auth and strips
    nothing is a bypass even while every other route strips correctly."""
    routes = _blocks_with(_code(), "forward_auth")
    assert routes, "no forward_auth routes found — the parse is broken"
    for body in routes:
        assert f"request_header -{header}" in body, (
            f"a route gates on forward_auth but does not strip {header}; a "
            f"client could set it and the gateway would pass it through"
        )


def test_the_strip_happens_before_the_auth_subrequest():
    """Order matters. Stripping AFTER forward_auth would leave the client's own
    header on the request the IdP sees, which is the request that decides
    whether to let them in at all."""
    for body in _blocks_with(_code(), "forward_auth"):
        auth_at = body.find("forward_auth")
        strips = [m.start() for m in re.finditer(r"request_header\s+-X-Sysible-", body)]
        assert strips, "a gated route strips nothing"
        # EVERY strip, not just the first. The first version of this check read
        # `body.find(...) < auth_at`, which only ever looked at the earliest
        # strip -- so moving ONE header's strip after forward_auth passed,
        # because the other three were still in front of it. Mutation caught
        # that; reading the test did not.
        late = [s for s in strips if s > auth_at]
        assert not late, (
            "%d of this route's identity-header strips happen AFTER "
            "forward_auth, so the IdP decides access from headers the client "
            "supplied" % len(late)
        )
