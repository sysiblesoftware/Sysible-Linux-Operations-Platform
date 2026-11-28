"""No component renders a secret's VALUE into a log, except where declared.

Finding number one of this QA sweep was Connect printing its generated admin
password to stdout. The IdP had reached the right conclusion earlier and left the
reasoning in a comment beside its own fix; Connect was still doing the thing that
comment calls out as wrong. Both files were internally consistent and one of them
was wrong, which is the shape that only shows up looking ACROSS components — and
the shape this sweep then hit twice more (`sysiblectl backup` writing 0644 while
backup_lib.py opens its archive 0600; Connect's login throttle keyed on a header
while four other components each wrote down why not to).

So the guard is cross-component, and it has to be: three per-component suites all
passed while the platform held this bug.

"Shown once" is not once. A container log is kept, `docker compose logs` replays
it to anyone who can read it for as long as the service lives, and a forced
password change mitigates that only once somebody actually signs in.

WHAT THIS DETECTS, and why it is phrased this way: a log call that RENDERS a
secret-named variable — f"password: {pw}", "x" + token, "%s" % secret,
.format(api_key) — not one that merely mentions the word. A first version flagged
twelve sites, nine of which were messages ABOUT a secret ("SSO_SHARED_SECRET is
empty"), which is the opposite of a disclosure: those are the diagnostics an
operator needs. A detector that cries wolf nine times out of twelve gets
switched off, so it looks at the interpolation rather than the string.

It also deliberately does NOT include a bare `key`: the updater logs which app
is being updated as `key` ("slep", "connect"), and three such lines were the
only other hits. `api_key`, `private_key` and the rest are still covered.
"""
import ast
import os
import pathlib
import re

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
SKIP = {"node_modules", "__pycache__", ".git", "dist", "venv", ".venv", "build",
        "site-packages", "tests"}

# Variable names whose VALUE is a secret. Bare `key` is excluded on purpose —
# see the module docstring.
SECRET_VAR = re.compile(
    r"^(pw|pwd|passwd|password|secret|token|api_key|apikey|private_key|privkey|"
    r"credential|passphrase|new_password|temp_pw|initial_pw|shared_secret)$", re.I)
LOGCALL = re.compile(r"^(print|log|logger|_log|audit|warn|info|debug|error|"
                     r"exception|critical)$")

# Declared exceptions. Each is a deliberate decision with a reason, asserted here
# so it stays deliberate rather than becoming a hole the pattern allows.
ALLOWED = {
    ("apps/connect/backend/auth.py", "could not write the password file"):
        "A read-only data dir is the one case where the log is all there is: an "
        "account nobody can sign into is worse than a logged password, and the "
        "line says why. The normal path writes 0600 and prints the PATH.",
    ("idp/app.py", "could not write the password file"):
        "The same fallback, for the same reason, in the component that reached "
        "this conclusion first.",
    ("idp/app.py", "This is the SHIPPED DEFAULT"):
        "The documented public default, printed on purpose: withholding a value "
        "that is in the docs protects nothing, and the line points at "
        "SLOP_ADMIN_PASSWORD=random for anyone exposed to a network. The "
        "generated-password machinery exists precisely so that a SECRET password "
        "is never the one being printed.",
}


def _rendered_secrets(expr):
    """Secret-named variables whose value this expression renders."""
    out = set()

    def _nm(n):
        return (n.id if isinstance(n, ast.Name)
                else n.attr if isinstance(n, ast.Attribute) else "")

    for n in ast.walk(expr):
        if isinstance(n, ast.FormattedValue):                 # f"...{pw}..."
            if SECRET_VAR.match(_nm(n.value) or ""):
                out.add(_nm(n.value))
        elif isinstance(n, ast.BinOp) and isinstance(n.op, (ast.Add, ast.Mod)):
            for side in (n.left, n.right):                    # "x" + pw / "%s" % pw
                if SECRET_VAR.match(_nm(side) or ""):
                    out.add(_nm(side))
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) \
                and n.func.attr == "format":                  # "{}".format(pw)
            for a in n.args:
                if SECRET_VAR.match(_nm(a) or ""):
                    out.add(_nm(a))
    return out


def _sites():
    """[(file, lineno, names, statement_text)] for every disclosure site."""
    out = []
    for py in sorted(REPO.rglob("*.py")):
        if any(p in SKIP for p in py.parts):
            continue
        try:
            src = py.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(src)
        except SyntaxError:
            continue
        lines = src.splitlines()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            nm = f.id if isinstance(f, ast.Name) else getattr(f, "attr", "")
            base = (f.value.id if isinstance(f, ast.Attribute)
                    and isinstance(f.value, ast.Name) else "")
            if not (LOGCALL.match(nm or "") or LOGCALL.match(base or "")):
                continue
            names = set()
            for a in list(node.args) + [k.value for k in node.keywords]:
                names |= _rendered_secrets(a)
            if not names:
                continue
            # The whole statement, so a declared exception can be matched on the
            # surrounding explanation rather than a line number that drifts.
            start = node.lineno - 1
            end = min(len(lines), getattr(node, "end_lineno", node.lineno) + 3)
            out.append((str(py.relative_to(REPO)), node.lineno, sorted(names),
                        "\n".join(lines[start:end])))
    return out


def test_the_detector_finds_the_known_deliberate_sites():
    """Guards the rest against passing because it found nothing. If this ever
    returns zero, the detector has stopped working, not the platform become
    perfect."""
    sites = _sites()
    assert len(sites) >= 3, (
        "only %d disclosure sites found — the detector has probably broken, "
        "since three deliberate ones are known to exist" % len(sites))
    files = {s[0] for s in sites}
    assert "idp/app.py" in files and "apps/connect/backend/auth.py" in files


def test_no_component_logs_a_secret_value_undeclared():
    """The guard. A new one fails here until somebody writes down why."""
    undeclared = []
    for path, lineno, names, text in _sites():
        if not any(path == f and marker in text for (f, marker) in ALLOWED):
            undeclared.append("%s:%d renders %s\n      %s"
                              % (path, lineno, names, text.splitlines()[0].strip()))
    assert not undeclared, (
        "these log statements render a secret's VALUE and are not declared:\n  "
        + "\n  ".join(undeclared) +
        "\n\nA container log is kept and `docker compose logs` replays it for as "
        "long as the service lives. Write the secret to a 0600 file and log the "
        "PATH (see _write_initial_password in idp/app.py or "
        "apps/connect/backend/auth.py), or add it to ALLOWED with the reason.")


def test_every_declared_exception_is_still_there():
    """A stale exception makes the list read as more considered than it is, and
    quietly widens what the next one can hide behind."""
    sites = _sites()
    for (f, marker), reason in ALLOWED.items():
        assert any(path == f and marker in text for path, _, _, text in sites), (
            "ALLOWED declares %s / %r but no such site exists any more — remove "
            "the row" % (f, marker))


def test_every_declared_exception_gives_a_real_reason():
    """The row is the argument for the exception. One word is a checkbox."""
    thin = [k for k, v in ALLOWED.items() if len((v or "").split()) < 10]
    assert not thin, "these exceptions do not explain themselves: %s" % thin


# The counterweight, and it has to be BEHAVIOURAL. The first version grepped the
# two modules for "_write_initial_password" and "0o600" — the precise blind spot
# this codebase keeps hitting, and mutation showed it: replacing the CALL with
# `where = None` left the function definition in the file, so the grep matched
# and the test passed while the password went to the log. A symbol being present
# is not that symbol being reached.
#
# So: run each component's real bootstrap in a child process, capture what it
# printed, look at the file it left, then fire each trigger that is supposed to
# remove that file and look again.
#
# Writing this found a real inconsistency. The IdP deleted the file on SIGN-IN
# and not on a password change; Connect deleted it on a password CHANGE and not
# on sign-in — while printing "it is deleted the first time this account signs
# in", which was simply untrue. In the normal flow they coincide, because the
# account is flagged must_change. An operator who signed into Connect and
# abandoned the forced change left the first password on disk. Both components
# now do both, and this test is why.

_PROBE = r"""
import contextlib, io, json, os, pathlib, re, stat, sys
which, d, root, trigger = sys.argv[1:5]
sys.path.insert(0, root)
os.chdir(root)

def snapshot():
    out = {}
    for p in pathlib.Path(d).rglob("*"):
        if p.is_file():
            out[p.name] = [stat.S_IMODE(p.stat().st_mode),
                           p.read_text(errors="replace")[:200]]
    return out

if which == "idp":
    os.environ.update(SLOP_DATA_DIR=d, SLOP_DB_PATH=os.path.join(d, "idp.db"),
                      SLOP_ADMIN_USER="admin", SLOP_ADMIN_PASSWORD="random",
                      SLOP_ADMIN_FORCE_CHANGE="0", SLOP_ALLOW_INSECURE_COOKIE="1")
    import app as m
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        m._init_db(); m._bootstrap_admin()
    printed, before = buf.getvalue(), snapshot()
    pw = (before.get("initial-password") or [0, ""])[1].strip()
    from starlette.testclient import TestClient
    H = {"Origin": "http://slop.lan", "Referer": "http://slop.lan/login"}
    with TestClient(m.app, base_url="http://slop.lan") as c:
        tok = re.search(r"name=csrf value='([^']+)'", c.get("/login").text).group(1)
        if trigger in ("signin", "change"):
            r = c.post("/login", data={"username": "admin", "password": pw,
                                       "csrf": tok}, headers=H,
                       follow_redirects=False)
            assert r.status_code in (302, 303), "sign-in failed: %s" % r.status_code
        if trigger == "change":
            # Re-create the file after the sign-in cleared it, so what this
            # measures is the CHANGE path's own clear and not the sign-in's.
            # The IdP's change route needs a session, so the two cannot be
            # separated any other way.
            m._write_initial_password(pw)
            assert (pathlib.Path(d) / "initial-password").exists()
            tok2 = re.search(r"name=csrf value='([^']+)'",
                             c.get("/account").text).group(1)
            r = c.post("/account/password",
                       data={"current": pw, "new1": "a-new-password-entirely",
                             "new2": "a-new-password-entirely", "csrf": tok2},
                       headers={"Origin": "http://slop.lan",
                                "Referer": "http://slop.lan/account"},
                       follow_redirects=False)
            assert r.status_code in (200, 302, 303), "change failed: %s" % r.status_code
else:
    os.environ.update(SYSIBLE_CONNECT_DATA=d)
    os.environ.pop("SYSIBLE_CONNECT_PASSWORD", None)
    import backend.auth as auth
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        auth.ensure_admin()
    printed, before = buf.getvalue(), snapshot()
    pw = (before.get("initial-password") or [0, ""])[1].strip()
    if trigger == "signin":
        assert auth.verify("admin", pw), "the written password does not authenticate"
        auth.new_session("admin")
    if trigger == "change":
        # No sign-in first: Connect's set_password is reachable on its own, so
        # the change path's clear can be measured in isolation here.
        auth.set_password("a-new-password-entirely")

print("@@" + json.dumps({"printed": printed, "before": before,
                         "after": sorted(snapshot())}))
"""
_ROOTS = {"idp": "idp", "connect": "apps/connect"}
PW_FILE = "initial-password"


def _probe(which, tmp_path, trigger="none"):
    import json
    import subprocess
    import sys as _sys
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("SLOP_", "SYSIBLE_")) and k != "PYTHONPATH"}
    r = subprocess.run([_sys.executable, "-c", _PROBE, which, str(tmp_path),
                        str(REPO / _ROOTS[which]), trigger],
                       capture_output=True, text=True, env=env)
    assert r.returncode == 0, "%s/%s probe failed:\n%s\n%s" % (
        which, trigger, r.stdout[-2000:], r.stderr[-2000:])
    return json.loads([l for l in r.stdout.splitlines() if l.startswith("@@")][-1][2:])


@pytest.mark.parametrize("which", ["idp", "connect"])
def test_the_generated_password_is_in_a_file_and_not_in_the_output(which, tmp_path):
    """Run the real bootstrap; compare what it printed with what it wrote."""
    got = _probe(which, tmp_path)
    assert PW_FILE in got["before"], (
        "%s wrote no password file; it printed:\n%s" % (which, got["printed"]))
    mode, content = got["before"][PW_FILE]
    secret = content.strip()
    assert secret, "%s wrote an empty password file" % which
    assert secret not in got["printed"], (
        "%s printed the generated password into its output:\n%s"
        % (which, got["printed"]))
    assert not (mode & 0o077), (
        "%s wrote the password file mode %o — any local user can read it"
        % (which, mode))
    assert PW_FILE in got["printed"], (
        "%s neither printed the password nor said where it is, so an operator "
        "cannot sign in at all:\n%s" % (which, got["printed"]))


@pytest.mark.parametrize("which", ["idp", "connect"])
@pytest.mark.parametrize("trigger", ["signin", "change"])
def test_the_file_is_gone_after_the_bootstrap_password_has_been_used(
        which, trigger, tmp_path):
    """Both triggers, both components. A first password readable on disk after it
    has stopped being the only way in is the logging mistake one layer quieter —
    and the two components used to cover one trigger each."""
    got = _probe(which, tmp_path, trigger=trigger)
    assert PW_FILE in got["before"], "%s wrote no password file to begin with" % which
    assert PW_FILE not in got["after"], (
        "%s kept %s after a %s (files left: %s)"
        % (which, PW_FILE, trigger, got["after"]))
