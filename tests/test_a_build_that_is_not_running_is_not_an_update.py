"""`update` must not report success over containers running the old code.

`docker compose up -d --build` exits 0 for two different outcomes: it built a new
image AND recreated the container onto it, or it built a new image and left the
container exactly where it was. Only the first is an update, and nothing told
them apart -- so a green `sysiblectl update slop` could leave every container
serving the code it was already serving.

This is the fault that cost a day from the outside: the checkout commit was
right, the image timestamp was right, both were checked repeatedly, and the
container was still older than both. The one comparison never made was the
container against the image.

So two questions are asked after the build, because they fail differently:

  1. Is the container's image the image its tag points at NOW? `docker inspect
     <container> --format {{.Image}}` against `docker image inspect <tag>
     --format {{.Id}}`. Either alone tells you nothing, which is precisely why
     either alone was what got looked at.
  2. Is the commit baked into that image the commit just built from? The compose
     file passes SYSIBLE_REV as a build arg and keeps it as an ENV, so a running
     container can be asked which source it came from.

These tests EXECUTE the real functions out of the shipped sysiblectl with docker
stubbed, because a Python restatement of a shell rule is a second thing to keep
in step and the shell one is what runs.
"""
import re
import subprocess
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CTL = ROOT / "apps/controller/deploy/sysiblectl"


def _extract(name):
    """Pull one shell function out of the real script, braces balanced."""
    src = CTL.read_text()
    start = src.index(f"\n{name}() {{") + 1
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


def _run(containers, want, tag_ids=None, revs=None, local_tags=()):
    """Drive _verify_build_landed against a stubbed docker.

    containers: list of (id, name, image_id, config_image, rev)
    tag_ids:    {tag: image_id_the_tag_points_at_now}
    local_tags: tags whose image has NO RepoDigests, i.e. built here, not pulled
    """
    tag_ids = tag_ids or {}
    lines = []
    for cid, name, img, ctag, rev in containers:
        lines.append(f"{cid}|{name}|{img}|{ctag}|{rev}")
    table = "\n".join(lines)
    tags = "\n".join(f"{t}|{i}" for t, i in tag_ids.items())
    script = textwrap.dedent("""\
        set -u
        _err()  { printf 'ERR %s\\n' "$*"; }
        _warn() { printf 'WARN %s\\n' "$*"; }
        _ok()   { printf 'OK %s\\n' "$*"; }
        _p_pretty() { printf 'Product'; }
        TABLE='@@TABLE@@'
        TAGS='@@TAGS@@'
        LOCAL_TAGS='@@LOCAL@@'
        _row() { printf '%s\\n' "$TABLE" | awk -F'|' -v id="$1" '$1==id'; }
        docker() {
          if [ "$1" = "inspect" ]; then
            id="$2"; fmt="$4"
            r="$(_row "$id")"
            case "$fmt" in
              *Config.Env*)   printf 'PATH=/usr/bin\\nSYSIBLE_REV=%s\\n' "$(printf '%s' "$r" | cut -d'|' -f5)" ;;
              *.Name*)        printf '/%s\\n' "$(printf '%s' "$r" | cut -d'|' -f2)" ;;
              *Config.Image*) printf '%s\\n' "$(printf '%s' "$r" | cut -d'|' -f4)" ;;
              *.Image*)       printf '%s\\n' "$(printf '%s' "$r" | cut -d'|' -f3)" ;;
            esac
            return 0
          fi
          if [ "$1 $2" = "image inspect" ]; then
            t="$3"; fmt="$5"
            case "$fmt" in
              *RepoDigests*)
                # A PULLED image carries at least one RepoDigest -- that digest
                # is what it was pulled by. One built here carries none.
                case " $LOCAL_TAGS " in *" $t "*) printf '0\\n' ;; *) printf '1\\n' ;; esac
                return 0 ;;
            esac
            v="$(printf '%s\\n' "$TAGS" | awk -F'|' -v t="$t" '$1==t{print $2}')"
            [ -n "$v" ] || return 1
            printf '%s\\n' "$v"; return 0
          fi
          return 0
        }
        _compose() { printf '%s\\n' "$TABLE" | awk -F'|' 'NF{print $1}'; }
        @@FNS@@
        _verify_build_landed slop '@@WANT@@'; echo "rc=$?"
        """)
    script = (script.replace("@@TABLE@@", table).replace("@@TAGS@@", tags)
                    .replace("@@LOCAL@@", " ".join(local_tags))
                    .replace("@@WANT@@", want)
                    .replace("@@FNS@@", _extract("_container_rev") + "\n"
                             + _extract("_verify_build_landed")))
    p = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    return p.stdout


def test_it_passes_when_every_container_is_the_build_just_made():
    out = _run(
        [("c1", "sysible-controller", "sha256:aaa", "sysible-controller:latest", "abc123"),
         ("c2", "sysible-slep", "sha256:bbb", "sysible-slep:latest", "abc123")],
        want="abc123",
        tag_ids={"sysible-controller:latest": "sha256:aaa",
                 "sysible-slep:latest": "sha256:bbb"})
    assert "rc=0" in out, out
    assert "All 2 built container(s)" in out, out


def test_the_tag_moving_alone_is_not_a_failure():
    """REVERSED, with evidence. This asserted that a moved tag over an unmoved
    container is a failure -- "nothing is running what was built".

    It is not, because BuildKit re-exports the image on EVERY build and mints a
    new manifest digest even when every layer was a cache hit. Measured on a live
    host: two consecutive updates of an unchanged checkout exported
    sysible-baseline as 9a6c98bc... and then 2db421ca..., with the container
    untouched in between. So this condition held after every single update, and
    the check reported eight containers as stale while all eight were serving the
    commit that had just been built.

    Worse, it was the first arm of an if/elif, so it shadowed the commit
    comparison that would have said so.

    The commit stamp is the test now: a container stamped with the commit this
    update built IS running what was built, whatever the tag has done since. The
    id difference is still printed, as a DETAIL of a commit failure, where it
    separates "compose never moved the container" from "the image itself was
    built from older source".
    """
    out = _run(
        [("c1", "sysible-controller", "sha256:OLD", "sysible-controller:latest", "abc123")],
        want="abc123",
        tag_ids={"sysible-controller:latest": "sha256:NEW"})
    assert "rc=0" in out, out
    assert "never moved onto it" not in out, out


def test_it_catches_a_container_built_from_another_commit():
    out = _run(
        [("c1", "sysible-slep", "sha256:aaa", "sysible-slep:latest", "oldrev")],
        want="abc123",
        tag_ids={"sysible-slep:latest": "sha256:aaa"})
    assert "rc=1" in out, out
    # The wording changed with the comparison; the property did not.
    assert "oldrev" in out and "abc123" in out, out
    assert "serving code from" in out or "built from" in out, out


def test_it_does_not_judge_images_this_platform_did_not_build():
    """caddy and postgres carry no build stamp. Failing on them would make the
    check cry wolf on every single update, which is how a check gets removed."""
    out = _run(
        [("c1", "sysible-gateway", "sha256:ccc", "caddy:2", ""),
         ("c2", "sysible-controller", "sha256:aaa", "sysible-controller:latest", "abc123")],
        want="abc123",
        tag_ids={"sysible-controller:latest": "sha256:aaa"})
    assert "rc=0" in out, out
    assert "All 1 built container(s)" in out, "the stock image was counted as ours"


def test_a_check_that_cannot_run_says_so_rather_than_passing_quietly():
    """No commit to compare against (not a git checkout). Silence here would read
    exactly like a successful verification."""
    out = _run([("c1", "sysible-controller", "sha256:aaa", "x:latest", "abc123")], want="")
    assert "rc=0" in out, out
    assert "Cannot confirm" in out, out


def test_the_update_path_refuses_when_the_build_did_not_land():
    """The wiring, not just the function: a mismatch has to stop `update` from
    reporting success, and be reported before the health verdict -- a container
    that is healthy and running last week's code is the whole point."""
    src = CTL.read_text()
    assert "_verify_build_landed \"$p\" \"$rev\" || land_rc=1" in src
    land = src.index('if [[ $land_rc -ne 0 ]]; then')
    health = src.index('if [[ $health_rc -ne 0 ]]; then')
    ok = src.index('_ok "$(_p_pretty "$p") updated')
    assert land < health < ok, \
        "the landed check must be reported before health and before success"


def test_the_remedy_it_names_is_a_command_that_exists():
    """The check told the operator to run

        sysiblectl <product> update --force-recreate

    and `update` accepted no such flag: up_extra was built only from
    --remove-orphans, so the flag was silently ignored and the second run failed
    exactly like the first. Found on a real host, by the operator, after the check
    fired correctly and then sent them nowhere.

    A diagnosis that names a command is only as good as the command."""
    src = CTL.read_text()
    # The remedy MOVED: `update` recreates a container that is behind by itself
    # now, so reaching this message means recreating did not help and the image
    # itself carries the older commit -- for which the command is `rebuild`.
    # Sending the operator round the --force-recreate loop again would be the
    # advice that wastes the trip, which is the same fault this test was written
    # for, pointed the other way.
    assert "Force it onto the new images" not in src, \
        "the old remedy is back, and `update` already does it"
    i = src.index("Rebuild from scratch")
    named = src[i:i + 400]
    verb = re.search(r'\$\(basename "\$0"\) (\w+)', named)
    assert verb, named
    assert re.search(rf'^\s*{verb.group(1)}\)', src, re.M) \
        or f'p_{verb.group(1)}()' in src, \
        f"the message names `{verb.group(1)}`, which sysiblectl does not accept"
    # --force-recreate is still ACCEPTED, because the check's own recovery and an
    # operator's hand-run both rely on it.
    assert re.search(r'"\$_ua" == "--force-recreate"', src), \
        "update no longer parses --force-recreate"
    assert re.search(r"force_recreate \)\) && up_extra\+=\(--force-recreate\)|"
                     r"\(\( force_recreate \)\) && up_extra\+=\(--force-recreate\)", src), \
        "the flag is parsed but never passed to compose"


def test_the_flag_is_off_unless_asked_for():
    """Recreating on every update is an outage on every update. The check exists
    so it can stay opt-in."""
    src = CTL.read_text()
    assert "local force_recreate=0" in src, \
        "force-recreate is not defaulted off"


# --- an image of OURS that lost its stamp is not a stock image ---------------
# `[[ -n "$got" ]] || continue` was commented "stock image, not built here". True
# of caddy or postgres; NOT true of one of ours whose build did not stamp it --
# and that is the case this whole function exists to catch, so skipping it
# reported the failure as a clean run.
#
# They are told apart without guessing at names: a PULLED image has a RepoDigest,
# because that digest is what it was pulled by. One built on this host has none.

def test_an_unstamped_image_built_here_is_reported_not_skipped():
    out = _run([("c1", "sysible-slep", "sha256:aaa", "slop-slep", "")],
               "deadbeef", tag_ids={"slop-slep": "sha256:aaa"},
               local_tags=("slop-slep",))
    assert "could not confirm" in out, (
        "an unstamped locally-built image was skipped in silence; that is the "
        f"failure this check exists to catch.\n{out}"
    )
    assert "sysible-slep" in out, f"the warning does not name the container:\n{out}"
    assert "rc=0" in out, "it must warn, not fail -- a host carrying a pre-stamp image is stranded otherwise"


def test_a_pulled_image_without_a_stamp_is_still_left_alone():
    """caddy, postgres and friends have no SYSIBLE_REV and never will. Warning
    about them on every update is how a warning stops being read."""
    out = _run([("c1", "slop-caddy", "sha256:bbb", "caddy:2", "")],
               "deadbeef", tag_ids={"caddy:2": "sha256:bbb"})
    assert "could not confirm" not in out, f"a pulled stock image was flagged:\n{out}"
    assert "rc=0" in out


def test_nothing_checked_does_not_read_as_everything_verified():
    """Silence after a check that examined nothing is indistinguishable from
    silence after a check that passed."""
    out = _run([("c1", "slop-caddy", "sha256:bbb", "caddy:2", "")],
               "deadbeef", tag_ids={"caddy:2": "sha256:bbb"})
    assert "nothing to verify" in out, (
        f"a run that verified no containers said nothing at all:\n{out}"
    )
