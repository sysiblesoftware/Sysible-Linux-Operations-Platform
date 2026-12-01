"""A .env that lost SYSIBLE_INTEGRATED must not make half the platform invisible.

Three services live behind compose's `integrated` profile: controller, slep and
connect. Without `--profile integrated`, compose does not CONSIDER them -- it
does not build them, does not recreate them, does not list them in `ps`. The
container goes on running whatever it was built from, and every command reports
success.

Found on a real host after three rounds of "I rebuilt and the feature still isn't
there": SLEP was running, the source had the change, the image had been built,
and `sysiblectl update slop` had never touched the service once, because
/opt/sysible-src/sysible-linux-operations-platform/.env had no
SYSIBLE_INTEGRATED line at all.

The fix infers from a CONTAINER of a profiled service, deliberately and not from
apps/ being present. The comment in _integrated_args rejects keying on the source
layout because "a pull must not silently change what `sysiblectl slop update`
brings up", which is correct -- and a container cannot arrive with a pull. It is a
fact about what the host is running, which is the question being asked.

These tests EXECUTE the real function with docker stubbed, because the one way to
get this wrong is subtle: the function's stdout IS the compose argument list.
"""
import re
import subprocess
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CTL = ROOT / "apps/controller/deploy/sysiblectl"


def _fn():
    src = CTL.read_text()
    start = src.index("_integrated_args() {")
    i = src.index("{", start)
    depth, j = 0, i
    while True:
        if src[j] == "{":
            depth += 1
        elif src[j] == "}":
            depth -= 1
            if depth == 0:
                break
        j += 1
    return src[start:j + 1]


def _run(tmp_path, env_line=None, containers=(), have_docker=True, owner='slop'):
    d = tmp_path / "slop"
    d.mkdir(parents=True, exist_ok=True)
    (d / "docker-compose.integrated.yml").write_text("services: {}\n")
    env = d / ".env"
    env.write_text((env_line + "\n") if env_line else "SOMETHING_ELSE=1\n")
    stub = ""
    if have_docker:
        names = " ".join(containers)
        stub = textwrap.dedent(f"""\
            docker() {{
              [ "$1" = "inspect" ] || return 0
              # `docker inspect <name>` (existence) vs `... --format <label>` (owner)
              known=0
              for n in {names or "''"}; do [ "$n" = "$2" ] && known=1; done
              [ "$known" = 1 ] || return 1
              case "$*" in *com.docker.compose.project*) printf '%s\\n' "{owner}" ;; esac
              return 0
            }}
            command() {{ [ "$2" = "docker" ] && return 0; builtin command "$@"; }}
            """)
    else:
        stub = 'command() { [ "$2" = "docker" ] && return 1; builtin command "$@"; }\n'
    script = stub + _fn() + f'\n_integrated_args "{d}/docker-compose.yml"\n'
    p = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60)
    return p.stdout, p.stderr, env.read_text()


def test_an_explicit_setting_is_honoured_untouched(tmp_path):
    out, err, env = _run(tmp_path, env_line="SYSIBLE_INTEGRATED=1")
    assert "--profile" in out and "integrated" in out
    assert "no SYSIBLE_INTEGRATED" not in err, "it second-guessed an explicit setting"
    assert env.count("SYSIBLE_INTEGRATED") == 1, "it rewrote a line that was already there"


def test_a_host_that_never_migrated_is_left_alone(tmp_path):
    """The case the original design protects: no flag, and no profiled service
    running. Turning the profile on there would change what comes up on a host
    whose apps are still three separate stacks."""
    out, err, env = _run(tmp_path, containers=())
    assert out.strip() == "", f"the profile was turned on with no evidence for it: {out!r}"
    assert "SYSIBLE_INTEGRATED" not in env


def test_a_running_profiled_service_is_evidence_enough(tmp_path):
    out, err, env = _run(tmp_path, containers=("sysible-slep",))
    assert "--profile" in out and "integrated" in out, \
        "slep is running and compose still would not be told to consider it"
    assert "sysible-slep" in err, "it inferred the mode and said nothing about it"


def test_the_note_never_reaches_the_argument_list(tmp_path):
    """THE failure mode to avoid: this function's stdout is handed to
    `docker compose` as arguments (see _compose's mapfile). A friendly message on
    stdout becomes a compose argument and breaks every command."""
    out, err, _ = _run(tmp_path, containers=("sysible-controller",))
    for line in out.splitlines():
        assert line in ("-f", "--profile", "integrated") or line.endswith(
            "docker-compose.integrated.yml"), \
            f"non-argument text on stdout would be passed to compose: {line!r}"
    assert "sysible:" in err, "the explanation was not written to stderr"


def test_it_records_what_it_inferred(tmp_path):
    """A mode guessed afresh on every invocation is its own trap."""
    _, _, env = _run(tmp_path, containers=("sysible-connect",))
    assert re.search(r"^SYSIBLE_INTEGRATED=1$", env, re.M), \
        "nothing was written back, so the next run guesses again"


def test_no_docker_means_no_guessing(tmp_path):
    """On a host with no docker there is no evidence either way, and inventing
    some would be worse than the silence."""
    out, _, env = _run(tmp_path, have_docker=False)
    assert out.strip() == ""
    assert "SYSIBLE_INTEGRATED" not in env


def test_another_stack_s_container_is_not_evidence(tmp_path):
    """`container_name` is a fixed string and the STANDALONE SLEP stack uses the
    same one. A host running SLEP from
    /opt/sysible-src/sysible-linux-engineering-platform therefore has a
    `sysible-slep` that has nothing to do with this project.

    Reading that as "integrated" is worse than reading nothing: compose would try
    to start a SECOND slep, collide on the name every time, and -- if the name
    were ever freed -- attach a fresh, empty data volume. That host exists; it is
    what caught this before it shipped."""
    out, err, env = _run(tmp_path, containers=("sysible-slep",),
                         owner="sysible-linux-engineering-platform")
    assert out.strip() == "", \
        "another project's container turned the integrated profile on here"
    assert "SYSIBLE_INTEGRATED" not in env, "it recorded a mode it had no evidence for"
    assert "not" in err and "another stack" in err, \
        "it silently ignored a name collision instead of reporting it"
