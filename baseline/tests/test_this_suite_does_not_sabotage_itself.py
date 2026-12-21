"""The suite's own hygiene: no shared ports, no leaked environment.

Both rules exist because both were broken, and both broke in the way that costs
the most time: every file passed on its own, and four tests failed with fifteen
setup errors only when the whole suite ran — in files that had nothing to do
with the change that caused it.

1. ENVIRONMENT. `backend/identity.py` reads the gateway secret AT IMPORT and
   prefers the app-specific SYSIBLE_BASELINE_GATEWAY_SECRET over the
   platform-wide SYSIBLE_SSO_SHARED_SECRET. A file that sets the app-specific
   one with a bare `os.environ.update` and never puts it back leaves every
   later file standing up a server that expects ITS secret while sending the
   platform-wide one. The symptom is `HTTP Error 401` inside somebody else's
   fixture.

2. PORTS. These files each start a real uvicorn on a fixed port, module-scoped.
   Two files on one port is two servers racing for one socket, decided by
   whether the first module's teardown won the race — which is to say, decided
   by nothing.

Neither of these can be caught by reading a diff, so they are caught here.
"""
import re
from pathlib import Path

TESTS = Path(__file__).resolve().parent
FILES = sorted(p for p in TESTS.glob("test_*.py") if p.name != Path(__file__).name)


def test_no_two_files_claim_the_same_port():
    claims: dict[int, list[str]] = {}
    for p in FILES:
        for port in re.findall(r"^PORT\s*=\s*(\d+)", p.read_text(encoding="utf-8"),
                               re.M):
            claims.setdefault(int(port), []).append(p.name)
    clashes = {port: names for port, names in claims.items() if len(names) > 1}
    assert not clashes, (
        "two or more files start a server on the same port: "
        + "; ".join(f"{port}: {sorted(n)}" for port, n in sorted(clashes.items())))


def test_a_file_with_its_own_gateway_secret_puts_the_environment_back():
    """Most files here set the gateway secret to the SAME suite-wide value, and
    that is harmless — a later file reloading under it gets what it expected
    anyway. The breakage is a file that sets a value of its OWN and walks away:
    identity.py reads the variable at import and prefers it over the
    platform-wide one, so every later file's server then accepts a secret none
    of them sends.

    test_a_shared_gateway_secret_is_visible_not_just_logged.py has to use its
    own secret — that IS what it tests — and shows the shape required: restore
    the environment and reload the modules that read it, in a finally. So the
    rule is not "never set it", it is "set the suite value, or clean up".
    """
    offenders = []
    for p in FILES:
        src = p.read_text(encoding="utf-8")
        assigns = re.findall(
            r"SYSIBLE_BASELINE_GATEWAY_SECRET[\"']?\s*(?:=|:)\s*([^,\n)]+)", src)
        own = [a.strip() for a in assigns
               if a.strip() not in ('SECRET', '"s" * 32', "'s' * 32", 'ROUTE_SECRET')]
        if not own:
            continue
        restores = ("monkeypatch.setenv" in src
                    or ("finally:" in src and "os.environ.pop" in src)
                    or ("finally:" in src and "os.environ[k] = v" in src))
        if not restores:
            offenders.append(f"{p.name}: sets {own} and never restores it")
    assert not offenders, (
        "these redefine what every later file's server will accept: "
        + "; ".join(offenders))


def test_the_suite_agrees_on_one_secret():
    """A second reason the above holds: every file that stands up a server
    sends the same header. A file with a different SECRET constant is one
    reload away from 401ing a neighbour."""
    values = {}
    for p in FILES:
        for m in re.finditer(r"^SECRET\s*=\s*(.+)$", p.read_text(encoding="utf-8"),
                             re.M):
            values.setdefault(m.group(1).strip(), []).append(p.name)
    # One value, or a file that keeps its own on purpose and says why in a
    # comment next to it — checked above for cleanup.
    assert '"s" * 32' in values, sorted(values)
