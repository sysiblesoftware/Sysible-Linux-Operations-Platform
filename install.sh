#!/bin/sh
# install.sh — stand up the whole CE SLOP stack from THIS repo, in one command.
#
# SLOP is the single front door for the Sysible apps. This installer brings up all
# of them so a standalone `git clone` of this repo is all you need:
#
#   1. Controller, SLEP and Connect are cloned to /opt/sysible-src/<repo> and
#      brought up as containers via the suite's unified `sysiblectl` CLI (which
#      this script installs, from the Controller checkout, so you can manage
#      everything afterward: sysiblectl status | update all | logs …).
#   2. The SLOP gateway (Caddy + portal) is brought up FROM THIS CHECKOUT, in
#      front of the apps — and it now bundles the Baseline module (the config time
#      machine) as a service in its own compose, so that comes up with the gateway.
#
# Usage (run from the repo root):
#   sudo ./install.sh              # apps + gateway (the whole stack)
#   sudo ./install.sh gateway      # ONLY the gateway (apps already running)
#   sudo ./install.sh apps         # ONLY the apps (no gateway)
#
# Requirements: git and Docker Engine + the compose plugin — this installer sets
# up both automatically if they're missing (Docker via its official script, with
# a distro-package fallback). Nothing is re-hosted — every app is cloned from its
# own official repo and built from source.
set -eu

CTL_REPO="https://github.com/sysiblesoftware/sysible-controller"
SLEP_REPO="https://github.com/sysiblesoftware/sysible-linux-engineering-platform"
CONNECT_REPO="https://github.com/sysiblesoftware/sysible-connect"
# Baseline is NOT cloned/run as a separate app — it's baked into the SLOP gateway
# stack (docker-compose.yml service `baseline`, built from ./baseline) and comes
# up with the gateway below.
SRC_DIR="${SYSIBLE_SRC_DIR:-/opt/sysible-src}"

# This SLOP checkout (resolve through a symlinked invocation too).
_SRC="$0"; command -v readlink >/dev/null 2>&1 && _SRC="$(readlink -f "$0" 2>/dev/null || echo "$0")"
HERE="$(cd "$(dirname "$_SRC")" && pwd)"

say()  { printf '%s\n' "$*"; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

# What to do (default: everything).
#
# INTEGRATED is the one-checkout layout: the Controller, SLEP and Connect are
# built from apps/ in THIS tree, by this repo's compose file, behind its
# `integrated` profile. Not the default yet, deliberately — a host already
# running the three apps the old way has their container names and ports taken,
# and switching it by surprise during an update is how a fleet's Controller
# database goes missing. docs/INTEGRATED.md has the migration. Pass --integrated
# to choose it; a FRESH host should.
WANT_APPS=1; WANT_GW=1; INTEGRATED=0
for _a in "$@"; do
  case "$_a" in
    --integrated) INTEGRATED=1 ;;
  esac
done
# The mode word is the first argument that is not a flag.
_MODE=all
for _a in "$@"; do
  case "$_a" in
    --*) : ;;
    *) _MODE="$_a"; break ;;
  esac
done
case "$_MODE" in
  all|"")   WANT_APPS=1; WANT_GW=1 ;;
  apps)     WANT_APPS=1; WANT_GW=0 ;;
  gateway|gw) WANT_APPS=0; WANT_GW=1 ;;
  *) die "unknown argument '$_MODE' (use: all | apps | gateway, with optional --integrated)" ;;
esac
if [ "$INTEGRATED" -eq 1 ]; then
  for _k in controller slep connect; do
    [ -d "$HERE/apps/$_k" ] || die "--integrated needs apps/$_k in this checkout; this tree does not have it"
  done
fi

[ "$(id -u)" -eq 0 ] || exec sudo -- "$0" "$@"

# Best-effort package install across the common distro package managers. Returns
# non-zero if it can't find a supported one (callers decide how to handle that).
_pm_install() {  # _pm_install <pkg>...
  if command -v apt-get >/dev/null 2>&1; then
    apt-get update -y >/dev/null 2>&1 || true
    DEBIAN_FRONTEND=noninteractive apt-get install -y "$@"
  elif command -v dnf >/dev/null 2>&1; then dnf install -y "$@"
  elif command -v yum >/dev/null 2>&1; then yum install -y "$@"
  elif command -v zypper >/dev/null 2>&1; then zypper --non-interactive install "$@"
  elif command -v pacman >/dev/null 2>&1; then pacman -Sy --noconfirm "$@"
  elif command -v apk >/dev/null 2>&1; then apk add "$@"
  else return 1
  fi
}

# WHICH DOCKER REPOSITORY THIS DISTRIBUTION TAKES.
#
# Docker publishes a per-distribution .repo file and nothing else resolves on an
# RPM host: `docker.io` is a Debian/Ubuntu package name, and `docker-ce` only
# exists once Docker's own repository is configured. Sysible's ISOs configure it
# (via sysible-release), so a Sysible host never noticed -- but a stock Rocky,
# Alma or CentOS Stream box had no docker package under any of the names tried
# above and stopped dead at this step.
#
# Returns the path segment Docker publishes under, or 1 when there is none.
# Amazon Linux deliberately returns 1: Docker publishes no amzn repository, and
# `dnf install docker` is Amazon's own supported package (tried separately).
_docker_repo_family() {
  # The path is overridable so this can be TESTED. Distribution detection is
  # exactly the kind of code that rots in silence -- a new ID_LIKE, a rename --
  # and a function that can only read the real /etc/os-release can only ever be
  # checked on the distribution you happen to be standing on.
  _osrel="${SYSIBLE_OS_RELEASE:-/etc/os-release}"
  _osid=""; _oslike=""
  if [ -r "$_osrel" ]; then
    _osid="$( . "$_osrel" 2>/dev/null; printf '%s' "${ID:-}" )"
    _oslike="$( . "$_osrel" 2>/dev/null; printf '%s' "${ID_LIKE:-}" )"
  fi
  case "$_osid" in
    fedora)                                 printf 'fedora\n'; return 0 ;;
    rhel|redhat)                            printf 'rhel\n';   return 0 ;;
    centos|rocky|almalinux|ol|oracle)        printf 'centos\n'; return 0 ;;
    amzn)                                   return 1 ;;
  esac
  case " $_oslike " in
    *fedora*)        printf 'fedora\n'; return 0 ;;
    *rhel*|*centos*) printf 'centos\n'; return 0 ;;
  esac
  return 1
}

# Add Docker's official repository on an RPM host. This is Docker's documented
# procedure for RHEL-family distributions -- a vendor repo fetched over HTTPS and
# signed by Docker's key -- NOT a script piped into a root shell, which is why it
# is safe to do automatically where get.docker.com is not.
_add_docker_repo_rpm() {
  _fam="$(_docker_repo_family)" || return 1
  _url="https://download.docker.com/linux/$_fam/docker-ce.repo"
  say "  adding Docker's official repository for $_fam ($_url)"
  if command -v dnf >/dev/null 2>&1; then
    dnf install -y dnf-plugins-core >/dev/null 2>&1 || true
    # dnf5 (Fedora 41+) renamed the subcommand and dropped --add-repo; try both.
    dnf config-manager --add-repo "$_url" >/dev/null 2>&1 \
      || dnf config-manager addrepo --from-repofile="$_url" >/dev/null 2>&1 \
      || return 1
  elif command -v yum >/dev/null 2>&1; then
    yum install -y yum-utils >/dev/null 2>&1 || true
    yum-config-manager --add-repo "$_url" >/dev/null 2>&1 || return 1
  else
    return 1
  fi
  return 0
}

# What to tell an operator whose distribution we could not install Docker on.
# The generic docs URL is correct everywhere and actionable nowhere: on an RPM
# host the useful answer is the three commands below, and on Arch or Alpine it is
# a package name. Printed instead of the URL alone.
_docker_install_hint() {
  if command -v dnf >/dev/null 2>&1 || command -v yum >/dev/null 2>&1; then
    _fam="$(_docker_repo_family || printf 'centos')"
    _mgr=dnf; command -v dnf >/dev/null 2>&1 || _mgr=yum
    printf '%s\n' "This distribution ships no 'docker' package, and Docker's own repository
  could not be added automatically. Docker's documented procedure here is:

      sudo $_mgr -y install ${_mgr}-plugins-core
      sudo $_mgr config-manager --add-repo https://download.docker.com/linux/$_fam/docker-ce.repo
      sudo $_mgr -y install docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
      sudo systemctl enable --now docker

  Then re-run this installer."
  elif command -v pacman >/dev/null 2>&1; then
    printf '%s\n' "On Arch: sudo pacman -S docker docker-compose && sudo systemctl enable --now docker, then re-run this installer."
  elif command -v apk >/dev/null 2>&1; then
    printf '%s\n' "On Alpine: sudo apk add docker docker-cli-compose && sudo rc-update add docker, then re-run this installer."
  else
    printf '%s\n' "Install Docker Engine + the compose plugin (https://docs.docker.com/engine/install/) and re-run this installer."
  fi
}

# git is needed to clone the apps — install it if it's missing.
if ! command -v git >/dev/null 2>&1; then
  say "== git not found — installing it =="
  _pm_install git || true
  command -v git >/dev/null 2>&1 || die "git is required and could not be installed automatically. Install git and re-run."
fi

# Docker Engine + the compose plugin run everything. If Docker is absent, install
# it (we're already root here). IMPORTANT ORDERING: prefer the apt/distro path
# FIRST. Sysible ISOs already configure the official Docker repo (via
# sysible-release, keyring /usr/share/keyrings/docker.gpg), and Debian ships
# docker.io — so a plain apt install works. The get.docker.com convenience script
# is only a LAST resort, because it adds its OWN docker source with a different
# Signed-By keyring, which collides with the pre-configured one and breaks apt
# with "Conflicting values set for option Signed-By".
if ! command -v docker >/dev/null 2>&1; then
  say "== Docker not found — installing Docker Engine + the compose plugin =="
  # Heal a prior get.docker.com run: if it left a docker.list next to a
  # pre-configured docker source (docker.sources), remove the stray so apt can
  # read its lists again (the two disagree on the keyring).
  if [ -f /etc/apt/sources.list.d/docker.list ] && [ -f /etc/apt/sources.list.d/docker.sources ]; then
    say "  removing a conflicting docker.list left by a previous run"
    rm -f /etc/apt/sources.list.d/docker.list
  fi
  # 1) The official engine from an already-configured repo (Sysible ISO / manual).
  _pm_install docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin 2>/dev/null \
    || _pm_install docker.io docker-compose-v2 2>/dev/null \
    || _pm_install docker.io docker-compose 2>/dev/null || true
  # 1b) An RPM host has none of those names until Docker's repository is
  #     configured, so configure it and try again. Also a plain `docker`, which is
  #     the package name on Arch, Alpine and Amazon Linux.
  if ! command -v docker >/dev/null 2>&1; then
    if _add_docker_repo_rpm; then
      _pm_install docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin 2>/dev/null || true
    fi
  fi
  if ! command -v docker >/dev/null 2>&1; then
    _pm_install docker docker-compose 2>/dev/null || _pm_install docker 2>/dev/null || true
  fi
  # 2) Only if apt couldn't provide docker at all, the vendor convenience script —
  #    but that pipes remote code straight into a ROOT shell with no chance to
  #    inspect it, so it is NOT run automatically. Require an explicit operator
  #    opt-in (SYSIBLE_ALLOW_DOCKER_CONVENIENCE_SCRIPT=1); otherwise fall through to
  #    the die below, which prints the official manual-install URL.
  if ! command -v docker >/dev/null 2>&1; then
    if [ "${SYSIBLE_ALLOW_DOCKER_CONVENIENCE_SCRIPT:-0}" = 1 ]; then
      say "  no docker package via apt — running the vendor install script (opt-in via SYSIBLE_ALLOW_DOCKER_CONVENIENCE_SCRIPT=1)"
      if command -v curl >/dev/null 2>&1; then curl -fsSL https://get.docker.com | sh || true
      elif command -v wget >/dev/null 2>&1; then wget -qO- https://get.docker.com | sh || true
      else _pm_install curl >/dev/null 2>&1 && { curl -fsSL https://get.docker.com | sh || true; }
      fi
    else
      say "  no docker package available from this host's package manager. The"
      say "  get.docker.com convenience script (curl | sh as root) is NOT run"
      say "  automatically. Re-run with SYSIBLE_ALLOW_DOCKER_CONVENIENCE_SCRIPT=1 to"
      say "  allow it, or:"
      say ""
      say "  $(_docker_install_hint)"
    fi
  fi
  command -v docker >/dev/null 2>&1 || die "Docker could not be installed automatically.

  $(_docker_install_hint)"
  # Enable + start the daemon so the rest of the install can use it immediately.
  systemctl enable --now docker 2>/dev/null || service docker start 2>/dev/null || true
  say "  Docker installed: $(docker --version 2>/dev/null || echo present)"
fi

# Make sure the Compose v2 plugin is present (the apps + gateway are compose stacks).
if ! docker compose version >/dev/null 2>&1 && ! command -v docker-compose >/dev/null 2>&1; then
  say "== installing the Docker Compose plugin =="
  _pm_install docker-compose-plugin 2>/dev/null || _pm_install docker-compose 2>/dev/null || true
  docker compose version >/dev/null 2>&1 || command -v docker-compose >/dev/null 2>&1 \
    || die "the Docker Compose plugin is required and could not be installed automatically. Install it (https://docs.docker.com/compose/install/) and re-run."
fi

# Let the human who ran this (via sudo) drive Docker — and therefore sysiblectl —
# WITHOUT sudo going forward, the standard Docker post-install step. The
# membership only takes effect on their next login; until then, sysiblectl
# transparently re-runs itself with sudo when it hits the root-owned socket.
if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != "root" ]; then
  getent group docker >/dev/null 2>&1 || groupadd docker 2>/dev/null || true
  if id -nG "$SUDO_USER" 2>/dev/null | tr ' ' '\n' | grep -qx docker; then :; else
    usermod -aG docker "$SUDO_USER" 2>/dev/null \
      && say "Added '$SUDO_USER' to the docker group — log out/in (or run 'newgrp docker') to use docker/sysiblectl without sudo."
  fi
fi

dirname_for() { basename "$1"; }

# ---- git must be able to FAIL, never BLOCK --------------------------------
# git writes its credential prompt to /dev/tty, which `>/dev/null 2>&1` does
# NOT catch. sysible-linux-operations-platform is a private repo, so an
# unauthenticated fetch gets a 401 and git stops on
#   Username for '"'"'https://github.com'"'"':
# and waits. Forever. With output redirected, all the operator sees is the
# "== updating ... ==" line and a cursor -- the `|| keep what is on disk`
# branch below is never reached. Reported from a real Workstation install.
#
# GIT_TERMINAL_PROMPT=0 makes git FAIL instead of asking. The empty askpass
# vars stop a desktop session popping a GUI credential dialog in its place,
# which on Workstation is the same hang with a window around it. BatchMode
# does the same for an ssh remote. A credential helper the operator has
# genuinely configured is left alone, so a host that DOES have access still
# fetches. The callers already treat non-zero as "keep the code on disk",
# which is exactly right on an airgapped or unauthenticated host.
_git() {
  GIT_TERMINAL_PROMPT=0 GIT_ASKPASS= SSH_ASKPASS= \
  GIT_SSH_COMMAND="${GIT_SSH_COMMAND:-ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new}" \
  git "$@"
}

# Where a product's source ACTUALLY is, which is not always where it would be
# cloned to.
#
# THIS checkout vendors the Controller, SLEP and Connect under apps/<product>,
# so a host with no route out already holds every one of them. Cloning a second
# copy of what this repo is carrying is pointless everywhere and impossible
# there -- and it was not optional: the Controller clone below is what installs
# the CLI, so it ran even for `install.sh gateway`, and that is the step an
# airgapped install died on. A standalone checkout still wins when it exists, so
# a host that cloned keeps tracking what it cloned.
dir_for() {  # dir_for <product> <repo-url>
  _std="$SRC_DIR/$(dirname_for "$2")"
  if [ -d "$_std/.git" ]; then printf '%s\n' "$_std"; return 0; fi
  _vnd="$HERE/apps/$1"
  if [ -d "$_vnd/deploy" ] || [ -f "$_vnd/docker-compose.yml" ]; then
    printf '%s\n' "$_vnd"; return 0
  fi
  printf '%s\n' "$_std"
}

clone_one() {  # clone_one <repo-url> [product]
  _d="$SRC_DIR/$(dirname_for "$1")"
  if [ -d "$_d/.git" ]; then
    say "== updating $(dirname_for "$1") =="
    if ! _git -C "$_d" pull --ff-only >/dev/null 2>&1; then
      # Not an error: an unreachable remote means this host keeps the code it
      # already has. Said plainly rather than letting git's raw "fatal: unable
      # to access" read as a failed install.
      say "  could not reach the remote — using the version already on disk."
    fi
  elif [ -n "${2:-}" ] && [ "$(dir_for "$2" "$1")" != "$_d" ]; then
    say "== using the $2 source vendored in this checkout =="
  else
    say "== cloning $(dirname_for "$1") =="; _git clone --depth 1 "$1" "$_d"
  fi
}

mkdir -p "$SRC_DIR"

# The Controller checkout ships the unified sysiblectl — clone it regardless (we
# need the CLI to drive every product, including this gateway) and put it on PATH.
CTL_DIR="$(dir_for controller "$CTL_REPO")"
clone_one "$CTL_REPO" controller || die "could not clone the Controller repo (check network/DNS) — nothing was installed."
# `sysiblectl` is the name; `sysible_ctl` is linked beside it because it is in
# every runbook, every shell history and this installer's own older copies. A
# Controller checkout from before the rename only ships the underscore name, so
# take whichever is there.
_ctl_src=""
for _c in "$CTL_DIR/deploy/sysiblectl" "$CTL_DIR/deploy/sysible_ctl"; do
  [ -x "$_c" ] && { _ctl_src="$_c"; break; }
done
if [ -n "$_ctl_src" ]; then
  ln -sf "$_ctl_src" /usr/local/bin/sysiblectl
  ln -sf "$_ctl_src" /usr/local/bin/sysible_ctl
  say "Installed sysiblectl -> /usr/local/bin/sysiblectl (and sysible_ctl, the old name)"
else
  die "the Controller checkout has no deploy/sysiblectl or deploy/sysible_ctl (older main?) — update and retry."
fi

# WHICH BUILD VERB THIS CLI SPEAKS.
#
# `rebuild` replaced `up`, but this installer and the Controller checkout it uses
# are separate repositories that reach a host at different times. Hard-coding
# either one means a window where the installer asks for a verb the CLI does not
# have, and every product fails with "'rebuild' is not a command" — which is
# exactly what happened the first time this was changed.
#
# So ASK IT, using its own parser and a product name that cannot exist. Both
# answers are refusals that happen during argument parsing, before anything
# touches Docker:
#   new CLI: 'rebuild' is a command, '__probe__' is not a product
#   old CLI: 'rebuild' is not a command at all
CTL_BUILD_VERB=up
if sysiblectl rebuild __probe__ 2>&1 | grep -q "is not a product"; then
  CTL_BUILD_VERB=rebuild
fi

# Everything below runs in containers, so the Docker daemon MUST be up. Start it
# and wait briefly, with a clear error (not a silent abort) if it never comes up.
if ! docker info >/dev/null 2>&1; then
  say "== starting the Docker daemon =="
  systemctl start docker 2>/dev/null || service docker start 2>/dev/null || true
  _i=0; while [ "$_i" -lt 10 ] && ! docker info >/dev/null 2>&1; do sleep 2; _i=$((_i+1)); done
fi
docker info >/dev/null 2>&1 || die "the Docker daemon is not running and could not be started (try: sudo systemctl start docker). Nothing can run in containers until it is up."

# ---- unified SSO shared secret (one per install; persisted in this repo's .env) ----
# The gateway stamps this secret on requests it proxies; each app trusts the
# gateway-asserted identity ONLY when the secret matches. Generate it once and
# reuse it, so the same value reaches the gateway AND all three apps.
ENV_FILE="$HERE/.env"
# _upsert_kv FILE KEY VALUE — set KEY=VALUE in an env file (0600), replacing an
# existing line or appending a new one.
#
# The value is handed to awk through the ENVIRONMENT and never interpolated into
# the expression. This used to be `sed "s|^$KEY=.*|$KEY=$VALUE|"`, which reads the
# VALUE as part of a sed replacement — and the values here are filesystem paths
# and URLs, where every one of sed's metacharacters is legitimate:
#
#   /opt/R&D/slop     -> `&` is "the whole match": became /opt/R<the whole line>D/slop
#   /opt/a|b/slop     -> `|` closed the expression: sed errored and the OLD value
#                        was silently kept, because the failure branch just drops
#                        the temp file and carries on
#   /opt/back\slash   -> the backslash was eaten
#
# Only on the REPLACE branch, so a first install was fine and the corruption
# appeared on the re-run. SYSIBLE_SLOP_DIR (the checkout Administration updates
# SLOP from) is one of the values that goes through here.
#
# awk -v would not fix it: -v processes escape sequences in the value, so the
# backslash case would still be wrong. ENVIRON does not.
#
# The temp file is created 0600 and renamed over the original — never `sed -i.bak`,
# whose .bak is 0644 and would leak the secret to any local reader before removal.
_upsert_kv() {
  _f="$1"; _k="$2"; _v="$3"
  if [ ! -f "$_f" ]; then ( umask 077; touch "$_f" ); fi
  chmod 600 "$_f" 2>/dev/null || true
  _t="$_f.tmp.$$"
  ( umask 077; : > "$_t" )
  if _uk="$_k" _uv="$_v" awk '
        BEGIN { k = ENVIRON["_uk"]; v = ENVIRON["_uv"]; seen = 0 }
        index($0, k "=") == 1 { if (!seen) { print k "=" v; seen = 1 } ; next }
        { print }
        END { if (!seen) print k "=" v }
      ' "$_f" > "$_t"; then
    mv "$_t" "$_f"
    chmod 600 "$_f" 2>/dev/null || true
  else
    # Never leave the caller believing a value was written. The old file is
    # untouched, which is the safe half; saying so is the other half.
    rm -f "$_t"
    return 1
  fi
}

# _upsert_env KEY VALUE — the same, for the platform's own .env.
_upsert_env() {
  _upsert_kv "$ENV_FILE" "$1" "$2"
}

# ---- rename pre-rebrand keys in the operator's .env ------------------------
# Baseline was called Baseline. Both spellings are honoured at runtime (the
# compose file falls back, the service falls back), so nothing here is required
# for the stack to work — it is required for the stack to stay READABLE.
#
# The last rename did not do this. Baseline was called D3lorean, the rename
# changed the product name and left the variables, and the Controller still
# reads SYSIBLE_D3LOREAN_PATHS today: an operator reading today's manual finds
# their running stack configured in the vocabulary of two dead products. One
# more layer and the .env becomes a dig site.
#
# So rename the KEY and keep the VALUE, exactly once, and only where the new key
# is not already present — never clobber a value the operator set deliberately
# under the current name.
_migrate_env_key() {
  _old="$1"; _new="$2"
  [ -f "$ENV_FILE" ] || return 0
  # Already on the new name? Leave both alone: the new one wins at runtime and
  # the operator's explicit choice is not ours to overwrite.
  grep -q "^${_new}=" "$ENV_FILE" 2>/dev/null && return 0
  _val="$(sed -n "s/^${_old}=\(.*\)$/\1/p" "$ENV_FILE" | tail -n1)"
  [ -n "$_val" ] || return 0
  _upsert_env "$_new" "$_val" || return 1
  # Drop the old line now that the value lives under the new key.
  _mt="$ENV_FILE.mig.$$"
  ( umask 077; : > "$_mt" )
  if _mk="$_old" awk 'index($0, ENVIRON["_mk"] "=") == 1 { next } { print }' \
       "$ENV_FILE" > "$_mt"; then
    mv "$_mt" "$ENV_FILE"; chmod 600 "$ENV_FILE" 2>/dev/null || true
    say "Renamed $_old to $_new in $ENV_FILE (same value)"
  else
    rm -f "$_mt"
  fi
}

# ---- undo the two-day Baseline rename, ONCE ---------------------------------
# Flashback was briefly renamed Sysible Baseline, and an earlier build of this
# installer migrated these keys to SYSIBLE_BASELINE_*. That rename is undone,
# and the name Baseline now belongs to a DIFFERENT product in this same stack —
# the Salt-driven config manager, which owns SYSIBLE_BASELINE_* for itself.
#
# So this migration runs in reverse, and it runs EXACTLY ONCE. After that, a
# SYSIBLE_BASELINE_AGENT_TOKEN in this file is the config manager's token and
# moving it would break that service instead. The marker below is what makes
# the difference between "a stray from the rename" and "another product's
# setting", and there is no way to tell them apart by inspection.
_FB_REVERT_MARK=SYSIBLE_FLASHBACK_UNRENAMED
if ! grep -q "^${_FB_REVERT_MARK}=1$" "$ENV_FILE" 2>/dev/null; then
  for _k in AGENT_TOKEN AGENT_BIND AGENT_PORT KEEP URL DATA DB LOCAL_USER \
            LOCAL_ROLE MAX_REQUEST_BYTES TRUST_GATEWAY_AUTH CONTROLLER_TIMEOUT_S; do
    _migrate_env_key "SYSIBLE_BASELINE_$_k" "SYSIBLE_FLASHBACK_$_k"
  done
  _migrate_env_key SLOP_BASELINE_UPSTREAM SLOP_FLASHBACK_UPSTREAM
  # Only mark it once there is a file to mark; a first install has nothing to
  # migrate and should not be stamped as though it did.
  #
  # `if/fi`, NOT `[ -f ... ] && ...`. This runs under `set -eu`, and an AND-list
  # whose test fails is the last command in this block — so on a FIRST INSTALL,
  # where there is no .env yet, the block exits 1 and takes the whole installer
  # down with it. Found by a test asserting the first-install path exits 0.
  if [ -f "$ENV_FILE" ]; then
    _upsert_env "$_FB_REVERT_MARK" 1
  fi
fi

# _app_compose_dir DIR — echo the directory that holds the app's compose file
# (its own root, or a deploy/ subdir), matching how sysiblectl finds it. That is
# the directory docker compose loads .env from, so it's where the SSO env must live.
_app_compose_dir() {
  for _d in "$1" "$1/deploy"; do
    for _f in docker-compose.yml docker-compose.yaml compose.yml compose.yaml; do
      [ -f "$_d/$_f" ] && { printf '%s\n' "$_d"; return 0; }
    done
  done
  return 1
}
# NOTE: must ALWAYS return 0. Under dash (Debian's /bin/sh) with `set -e`, a
# `VAR="${X:-$(fn)}"` assignment whose command substitution returns non-zero aborts
# the whole script — silently. On a first run there is no .env yet, so a function
# that returned non-zero here killed install.sh right after installing the CLI,
# before it ever cloned the apps. Return 0 explicitly (and belt-and-suspenders the
# call site with `|| true`).
_secret_from_env() {
  [ -f "$ENV_FILE" ] || return 0
  sed -n 's/^SYSIBLE_SSO_SHARED_SECRET=\(..*\)$/\1/p' "$ENV_FILE" | tail -n1
}
SSO_SECRET="${SYSIBLE_SSO_SHARED_SECRET:-$(_secret_from_env || true)}"
if [ -z "$SSO_SECRET" ]; then
  SSO_SECRET="$(openssl rand -hex 32 2>/dev/null || head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  # /bin/sh has no `pipefail`, so a partial failure in the /dev/urandom fallback
  # pipe (head|od|tr) is masked and could yield a short/empty secret. This secret
  # is the WHOLE app-trust boundary, so refuse to proceed unless it's the full
  # 64 hex chars we asked for — a weak or truncated secret must never be shipped.
  case "$SSO_SECRET" in
    *[!0-9a-f]* | "") die "failed to generate a valid SSO shared secret (need 64 hex chars)." ;;
  esac
  [ "${#SSO_SECRET}" -eq 64 ] || die "generated SSO shared secret is not 64 hex chars (got ${#SSO_SECRET})."
  _upsert_env SYSIBLE_SSO_SHARED_SECRET "$SSO_SECRET"
  say "Generated a unified-SSO shared secret into $ENV_FILE"
fi
export SYSIBLE_SSO_SHARED_SECRET="$SSO_SECRET"

# ---- updater secret (one per install; persisted in this repo's .env) ---------
# The updater holds the host's DOCKER SOCKET — root-equivalent — and it is the one
# component whose whole job is to run privileged commands on the host. Every other
# service on this network carries SYSIBLE_SSO_SHARED_SECRET, so authenticating the
# updater with that same value made a flaw in ANY of them (Baseline, the
# Visualizer, the gateway) a one-hop path to the socket: read the secret out of
# your own environment, POST to updater:8080, done. This secret is known only to
# the IdP and the updater, so that hop no longer exists.
_upd_secret_from_env() {
  [ -f "$ENV_FILE" ] || return 0
  sed -n 's/^SYSIBLE_UPDATER_SECRET=\(..*\)$/\1/p' "$ENV_FILE" | tail -n1
}
UPD_SECRET="${SYSIBLE_UPDATER_SECRET:-$(_upd_secret_from_env || true)}"
if [ -z "$UPD_SECRET" ]; then
  UPD_SECRET="$(openssl rand -hex 32 2>/dev/null || head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  # Same reasoning as the SSO secret: /bin/sh has no pipefail, so a partial failure
  # in the /dev/urandom fallback pipe is masked. This one guards a root shell on
  # the host, so a short or empty value must never ship.
  case "$UPD_SECRET" in
    *[!0-9a-f]* | "") die "failed to generate a valid updater secret (need 64 hex chars)." ;;
  esac
  [ "${#UPD_SECRET}" -eq 64 ] || die "generated updater secret is not 64 hex chars (got ${#UPD_SECRET})."
  _upsert_env SYSIBLE_UPDATER_SECRET "$UPD_SECRET"
  say "Generated an updater secret into $ENV_FILE"
fi
export SYSIBLE_UPDATER_SECRET="$UPD_SECRET"

# ---- Baseline's own gateway secret (one per install; persisted in this .env) --
# Baseline checks THIS instead of the platform-wide SYSIBLE_SSO_SHARED_SECRET
# when deciding whether to believe an asserted X-Sysible-User / X-Sysible-Role.
# Its container publishes :8080 on the docker bridge so the Controller (a
# container in a different compose project) can reach the agent API — and that
# same port serves the browser console. With the platform-wide secret, which
# EVERY service on this network holds, a flaw in any one of them was one hop
# from a forged Baseline superuser: read the secret out of your own environment,
# POST to the bridge port, declare a state. A Baseline state runs as root on
# every host it is assigned to.
#
# Three holders now: the gateway (which stamps it for /baseline only), Baseline
# itself, and the Visualizer (which reads Baseline's run feed directly). Same
# split, and same reasoning, as SYSIBLE_UPDATER_SECRET above.
#
# docker-compose.yml falls back to the shared secret when this is unset, so an
# install that has not re-run this script keeps working — Baseline warns about it
# on every start.
_bl_gw_secret_from_env() {
  [ -f "$ENV_FILE" ] || return 0
  sed -n 's/^SYSIBLE_BASELINE_GATEWAY_SECRET=\(..*\)$/\1/p' "$ENV_FILE" | tail -n1
}
BL_GW_SECRET="${SYSIBLE_BASELINE_GATEWAY_SECRET:-$(_bl_gw_secret_from_env || true)}"
if [ -z "$BL_GW_SECRET" ]; then
  BL_GW_SECRET="$(openssl rand -hex 32 2>/dev/null || head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  # Same reasoning as the SSO and updater secrets: /bin/sh has no pipefail, so a
  # partial failure in the /dev/urandom fallback pipe is masked, and a short or
  # empty value here would be a forged superuser on a tool that runs as root.
  case "$BL_GW_SECRET" in
    *[!0-9a-f]* | "") die "failed to generate a valid Baseline gateway secret (need 64 hex chars)." ;;
  esac
  [ "${#BL_GW_SECRET}" -eq 64 ] || die "generated Baseline gateway secret is not 64 hex chars (got ${#BL_GW_SECRET})."
  _upsert_env SYSIBLE_BASELINE_GATEWAY_SECRET "$BL_GW_SECRET"
  say "Generated a Baseline gateway secret into $ENV_FILE"
fi
export SYSIBLE_BASELINE_GATEWAY_SECRET="$BL_GW_SECRET"

# ---- Baseline agent token (one per install; persisted in this repo's .env) ----
# Baseline's snapshot-ingest and restore endpoints are authenticated by a bearer
# token, and they FAIL CLOSED when it is unset — so without this, config backups
# silently never happen and the console stays on "No host has reported a config
# backup yet". Minted here exactly like the SSO secret, and handed to the
# Controller below, which is the only thing that talks to those endpoints.
# BOTH spellings, and the old one is not optional. If an upgrade failed to find
# the existing token it would mint a FRESH one — and the token is what every
# host's config backup authenticates with. The console would go quiet across the
# whole fleet, with both halves looking correctly configured.
_fb_token_from_env() {
  [ -f "$ENV_FILE" ] || return 0
  # FLASHBACK's own key WINS, and the Baseline one is only a fallback for an
  # install written before these two were told apart. One sed over both keys
  # taking the last line picked whichever happened to sit lower in the file —
  # so a correctly configured install, which has both, handed Flashback
  # Baseline's token.
  _fbt="$(sed -n 's/^SYSIBLE_FLASHBACK_AGENT_TOKEN=\(..*\)$/\1/p' "$ENV_FILE" | tail -n1)"
  [ -n "$_fbt" ] || _fbt="$(sed -n 's/^SYSIBLE_BASELINE_AGENT_TOKEN=\(..*\)$/\1/p' "$ENV_FILE" | tail -n1)"
  printf '%s' "$_fbt"
}
# FLASHBACK's own name first. The rebrand left this block reading and writing
# SYSIBLE_BASELINE_AGENT_TOKEN — Baseline's key — so Flashback's token was
# stored under Baseline's name, SYSIBLE_FLASHBACK_AGENT_TOKEN was never written
# at all, and docker-compose.yml (which passes each service its OWN key) started
# the Flashback container with an empty token. Agent auth fails closed, so
# config backup was refused fleet-wide.
FB_TOKEN="${SYSIBLE_FLASHBACK_AGENT_TOKEN:-$(_fb_token_from_env || true)}"
if [ -z "$FB_TOKEN" ]; then
  FB_TOKEN="$(openssl rand -hex 32 2>/dev/null || head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  # Same reasoning as the SSO secret: /bin/sh has no pipefail, so a partial
  # failure in the /dev/urandom fallback pipe is masked. This token guards read
  # AND write access to every host's stored configuration, so refuse anything
  # that is not the full 64 hex chars rather than shipping a weak one.
  case "$FB_TOKEN" in
    *[!0-9a-f]* | "") die "failed to generate a valid Baseline agent token (need 64 hex chars)." ;;
  esac
  [ "${#FB_TOKEN}" -eq 64 ] || die "generated Baseline agent token is not 64 hex chars (got ${#FB_TOKEN})."
  _upsert_env SYSIBLE_FLASHBACK_AGENT_TOKEN "$FB_TOKEN"
  say "Generated a Flashback agent token into $ENV_FILE"
fi
# Persisted under Flashback's name even when it was FOUND under Baseline's: an
# install from before this fix has it there, and leaving it would mean the key
# compose actually reads stays empty for ever.
_upsert_env SYSIBLE_FLASHBACK_AGENT_TOKEN "$FB_TOKEN"
export SYSIBLE_FLASHBACK_AGENT_TOKEN="$FB_TOKEN"
# Where the Controller reaches Baseline's agent API: the loopback port the
# compose file publishes (see docker-compose.yml). Overridable for a split host.
# host.docker.internal, NOT 127.0.0.1: the Controller runs in a container here,
# and inside it loopback is the container itself. Its compose maps that name to
# the host gateway. Override for a Controller on a different machine.
FB_URL="${SYSIBLE_BASELINE_URL:-${SYSIBLE_FLASHBACK_URL:-http://host.docker.internal:${SYSIBLE_BASELINE_AGENT_PORT:-${SYSIBLE_FLASHBACK_AGENT_PORT:-8770}}}}"
# ...and the address Baseline must LISTEN on for that to be reachable. These two
# lines are one decision and were previously made in two places that disagreed:
# this file said "the Controller runs in a container", docker-compose.yml said it
# "runs on the host" and bound the agent port to 127.0.0.1. The compose half won
# at runtime, so the Controller dialled the bridge gateway, found nothing
# listening on the host's loopback, and every snapshot was refused.
#
# Ask docker for the real gateway rather than assuming 172.17.0.1 — a host with a
# customised default bridge subnet has a different one, and guessing there fails
# exactly as silently.
_bridge_gateway() {
  docker network inspect bridge \
    -f '{{ range .IPAM.Config }}{{ .Gateway }}{{ end }}' 2>/dev/null \
    | awk '{print $1}'
}
# FLASHBACK's own name, persisted under FLASHBACK's own name. The rebrand left
# this block reading and writing SYSIBLE_BASELINE_AGENT_BIND, so the key
# docker-compose.yml passes to the FLASHBACK container was never written and
# that container fell back to the file's hard-coded 172.17.0.1 — which is only
# right on a host whose docker bridge happens to be the default one. The
# function right above exists precisely because it often is not, and the
# comment above THAT describes this exact failure happening once already.
FB_BIND="${SYSIBLE_FLASHBACK_AGENT_BIND:-${SYSIBLE_BASELINE_AGENT_BIND:-}}"
if [ -z "$FB_BIND" ]; then
  FB_BIND="$(_bridge_gateway)"
  [ -n "$FB_BIND" ] || FB_BIND="172.17.0.1"
fi
export SYSIBLE_FLASHBACK_AGENT_BIND="$FB_BIND"
_upsert_kv "$ENV_FILE" SYSIBLE_FLASHBACK_AGENT_BIND "$FB_BIND" 2>/dev/null || true

# ---- Baseline controller token (one per install; persisted in this repo's .env)
# Baseline's desired-state and result endpoints are authenticated by a bearer
# token and FAIL CLOSED when it is unset — so without this, configuration
# management silently never happens and the console stays empty. Minted exactly
# like Flashback's, and handed to the Controller below, which is the only thing
# that talks to those endpoints.
#
# A SEPARATE TOKEN FROM FLASHBACK'S, deliberately. They are different services
# with different powers: Flashback's token reads and writes a host's stored
# configuration, Baseline's declares what a host must become. One token for both
# means a compromise of either is a compromise of both.
_bl_token_from_env() {
  [ -f "$ENV_FILE" ] || return 0
  sed -n 's/^SYSIBLE_BASELINE_AGENT_TOKEN=\(..*\)$/\1/p' "$ENV_FILE" | tail -n1
}
BL_TOKEN="${SYSIBLE_BASELINE_AGENT_TOKEN:-$(_bl_token_from_env || true)}"
# ...unless what we found is FLASHBACK's. Before this fix the block above wrote
# Flashback's token into SYSIBLE_BASELINE_AGENT_TOKEN, so this read it straight
# back and the two services shared one token — the exact thing the comment above
# says must not happen. A token equal to Flashback's is not Baseline's; mint one.
if [ -n "$BL_TOKEN" ] && [ "$BL_TOKEN" = "$FB_TOKEN" ]; then
  BL_TOKEN=""
  say "Baseline was sharing Flashback's agent token; issuing it one of its own."
fi
if [ -z "$BL_TOKEN" ]; then
  BL_TOKEN="$(openssl rand -hex 32 2>/dev/null || head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  case "$BL_TOKEN" in
    *[!0-9a-f]* | "") die "failed to generate a valid Baseline token (need 64 hex chars)." ;;
  esac
  [ "${#BL_TOKEN}" -eq 64 ] || die "generated Baseline token is not 64 hex chars (got ${#BL_TOKEN})."
  _upsert_env SYSIBLE_BASELINE_AGENT_TOKEN "$BL_TOKEN"
  say "Generated a Baseline token into $ENV_FILE"
fi
_upsert_env SYSIBLE_BASELINE_AGENT_TOKEN "$BL_TOKEN"
export SYSIBLE_BASELINE_AGENT_TOKEN="$BL_TOKEN"
BL_URL="${SYSIBLE_BASELINE_URL:-http://host.docker.internal:${SYSIBLE_BASELINE_AGENT_PORT:-8771}}"
# Baseline's own, computed independently. It reads only ITS key now: reading
# the Baseline name after the Flashback block had written the bind address
# there meant the two were always the same value by accident rather than
# because they are on the same host.
BL_BIND="${SYSIBLE_BASELINE_AGENT_BIND:-}"
if [ -z "$BL_BIND" ]; then
  BL_BIND="$(_bridge_gateway)"
  [ -n "$BL_BIND" ] || BL_BIND="172.17.0.1"
fi
export SYSIBLE_BASELINE_AGENT_BIND="$BL_BIND"
_upsert_kv "$ENV_FILE" SYSIBLE_BASELINE_AGENT_BIND "$BL_BIND" 2>/dev/null || true

# Where THIS checkout lives. The updater sidecar bind-mounts it (docker-compose.yml)
# so SLOP can be updated from its own Administration page, and the mount target has
# to be the path the checkout has on the HOST — the `docker compose` the updater
# runs is resolved by the host daemon. It was previously passed only as a one-shot
# env var on the `sysiblectl slop rebuild` line below, so every LATER recreate fell back
# to the conventional /opt/sysible-src path, which is not where install.sh is run
# from: the updater then saw no checkout and Administration reported SLOP as "not
# installed on this host". Persisted here so it survives every future recreate.
export SYSIBLE_SLOP_DIR="$HERE"
_upsert_kv "$ENV_FILE" SYSIBLE_SLOP_DIR "$HERE" 2>/dev/null || true

# ---- the three apps (best-effort: one failing never stops the rest) ------
FAILED=""
# The one-checkout layout: nothing to clone. The three apps are built from
# apps/ by this repo's compose file, so the loop below -- which clones three
# repositories over a network that might only half-work, and whose "could not
# clone slep - skipping it" left a host that looked installed and was not -- has
# nothing to do. Their SSO secret, trust flag and URL prefix are not written into
# three .env files either: the prefix is a build-arg literal per service and the
# secret is the platform's own, already in the .env beside this compose file.
if [ "$INTEGRATED" -eq 1 ] && [ "$WANT_APPS" -eq 1 ]; then
  say
  say "============================================================"
  say " apps — built from this checkout (apps/), not cloned"
  say "============================================================"
  say "  controller, slep and connect are services of this compose project."
  WANT_APPS=0
  _upsert_kv "$ENV_FILE" SYSIBLE_INTEGRATED 1
  # AND the profile those three sit behind, in the .env rather than on any one
  # command line. Compose reads COMPOSE_PROFILES from the project .env, so
  # every later `docker compose ...` run from this directory carries it --
  # including the updater's, which runs `up -d --build` from a literal argv it
  # deliberately does not let callers extend.
  #
  # Without it the three are not merely skipped at START: compose does not
  # BUILD or RECREATE a service whose profile is off, and says nothing about
  # having left it out. So an update pulled new code, rebuilt the six
  # unprofiled services, left the Controller, SLEP and Connect running the
  # image they already had, and the screen reported the platform up to date --
  # which was true of the checkout and false of the three apps an operator
  # actually looks at.
  _upsert_kv "$ENV_FILE" COMPOSE_PROFILES integrated
  # AND THE OTHER HALF OF THAT SWITCH. The profile brings the three apps up as
  # services; docker-compose.integrated.yml is what points the gateway AT them,
  # by service name. Leave it off a command and the gateway keeps dialling
  # host.docker.internal, finds nothing now that the apps are on this network,
  # and all three report down on a platform that is running perfectly well.
  #
  # It goes in the .env for exactly the reason the profile does: the updater
  # runs `docker compose up -d --build` from a literal argv it does not let
  # callers extend, so an automatic update recreated the gateway without the
  # overlay and took the Controller, SLEP and Connect down with it. An explicit
  # -f still wins, so sysiblectl's own invocations are unaffected.
  _upsert_kv "$ENV_FILE" COMPOSE_FILE docker-compose.yml:docker-compose.integrated.yml
fi
if [ "$WANT_APPS" -eq 1 ]; then
  # The host's LAN IP — where the Controller publishes its backend/agent API on :9000.
  # Same detection sysiblectl uses when it seeds the Controller's advertised address.
  # Connect (all-in-one SLOP host) auto-attaches to the local Controller at this address
  # over SSO, so the operator never has to "log in to the Controller" from Connect.
  HOST_ADDR="${SYSIBLE_CONTROLLER_ADDR:-}"
  [ -n "$HOST_ADDR" ] || HOST_ADDR="$(ip route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src"){print $(i+1); exit}}')"
  # controller (already cloned above) + slep + connect. The 4th field is each
  # app's "trust the SLOP gateway identity" flag — set to 1 here so the app trusts
  # the gateway-asserted identity (guarded by the shared secret above).
  for entry in "controller|$CTL_REPO|SYSIBLE_CONTROLLER_DIR|SYSIBLE_WEBGUI_TRUST_SSO" \
               "slep|$SLEP_REPO|SYSIBLE_SLEP_DIR|SLEP_TRUST_GATEWAY_AUTH" \
               "connect|$CONNECT_REPO|SYSIBLE_CONNECT_DIR|SYSIBLE_CONNECT_TRUST_GATEWAY_AUTH"; do
    p="${entry%%|*}"; r1="${entry#*|}"; repo="${r1%%|*}"; r2="${r1#*|}"
    var="${r2%%|*}"; trust="${r2#*|}"
    say
    say "============================================================"
    say " $p — cloning the code, then building + starting its container(s)"
    say "============================================================"
    if [ "$p" != "controller" ] && ! clone_one "$repo" "$p"; then
      FAILED="$FAILED $p(clone)"; say "  WARNING: could not clone $p — skipping it."; continue
    fi
    _dir="$(dir_for "$p" "$repo")"
    # PERSIST the SSO secret + trust flag + base path into the app's OWN compose
    # .env, so they survive EVERY future recreate. Without this the values only
    # existed in the ambient env of the single install-time `up` below; any later
    # `docker compose up -d` / `sysiblectl rebuild`/`update` brought the app up
    # with an empty secret and trust=0 (docker resolves ${VAR:-default}), so it
    # failed closed and fell back to its OWN login — the SSO "stopped working after
    # a redeploy" bug. docker compose auto-loads this .env from the compose dir.
    # Connect auto-attaches to the LOCAL Controller over SSO — hand it that URL
    # (host LAN IP + the Controller's published :9000). No machine API key needed:
    # Connect authenticates to the Controller with the shared secret. Persisted into
    # the app's .env (which docker compose auto-loads), so it survives every recreate.
    #
    # This is a SEED, not a permanent answer, and the persistence that makes it
    # survive a recreate is exactly what made it dangerous: HOST_ADDR is one
    # `ip route get` from install time, so when a host came back on a different
    # subnet this file kept pointing Connect at an address nobody answers at.
    # Connect now treats an IP in this variable as a starting value only and moves
    # onto whatever host the portal is actually reached at (backend/controller.py's
    # note_gateway_host / _preferred_url). Writing it is still right: on a fresh
    # install, before any browser has arrived, it is the only address we know.
    if _cdir="$(_app_compose_dir "$_dir")"; then
      _aenv="$_cdir/.env"
      _upsert_kv "$_aenv" SYSIBLE_SSO_SHARED_SECRET "$SSO_SECRET"
      _upsert_kv "$_aenv" "$trust" 1
      _upsert_kv "$_aenv" SYSIBLE_BASE_PATH "/$p/"
      # The Controller relays its agents' config snapshots to Baseline, so it —
      # and only it — needs the agent token. Persisted here for the same reason
      # as the SSO secret: otherwise it lives only in this run's ambient env and
      # the next `docker compose up -d` brings the Controller back without it.
      if [ "$p" = "controller" ]; then
        # TWO services, two ports, two tokens. Flashback holds what a host's
        # configuration WAS; Baseline declares what it must BECOME. This wrote
        # FB_URL and FB_TOKEN under BASELINE's names, so the Controller's
        # desired-state client was pointed at Flashback's port — and its
        # Flashback client, whose own names were never written at all, fell back
        # to those same Baseline names and reached the same place. One service
        # addressed twice, the other not at all.
        _upsert_kv "$_aenv" SYSIBLE_FLASHBACK_URL "$FB_URL"
        _upsert_kv "$_aenv" SYSIBLE_FLASHBACK_AGENT_TOKEN "$FB_TOKEN"
        _upsert_kv "$_aenv" SYSIBLE_BASELINE_URL "$BL_URL"
        _upsert_kv "$_aenv" SYSIBLE_BASELINE_AGENT_TOKEN "$BL_TOKEN"
      fi
      if [ "$p" = "connect" ] && [ -n "$HOST_ADDR" ]; then
        _upsert_kv "$_aenv" SYSIBLE_CONNECT_CONTROLLER_URL "https://$HOST_ADDR:9000"
      fi
      # Take the app's CONSOLE off every interface. SLOP is meant to be the front
      # door, but each app also published its console on 0.0.0.0 — so the gateway's
      # HSTS/CSP/frame headers and the IdP's central login throttle could all be
      # skipped by going straight to :8800 / :8810 / :8700. (Not an authentication
      # bypass: the apps fail closed without the shared secret, and SLEP refuses a
      # local login under SSO. This is surface area, not a way in.)
      #
      # Bound to the docker bridge gateway, which is how Caddy reaches them
      # (host.docker.internal) — reachable from this host and its containers, not
      # from the network. Exactly what the Baseline agent port already does, and
      # what connect's own compose comment has always said the installer would do.
      #
      # NOT the Controller's :9000. That is the agent/CLI API and managed hosts on
      # the network must reach it; binding it here would strand the whole fleet.
      case "$p" in
        controller) _bind_var=SYSIBLE_CONTROLLER_CONSOLE_BIND ;;
        slep)       _bind_var=SYSIBLE_SLEP_BIND ;;
        connect)    _bind_var=SYSIBLE_CONNECT_BIND ;;
        *)          _bind_var="" ;;
      esac
      if [ -n "$_bind_var" ] && [ -n "$FB_BIND" ]; then
        _upsert_kv "$_aenv" "$_bind_var" "$FB_BIND"
      fi
    fi
    # Pass the app dir, turn its SSO trust flag on, and build its front end under
    # the gateway path prefix (/controller/ etc.) so its assets + API calls resolve
    # on the one shared origin (see gateway/Caddyfile). The shared secret is NOT
    # passed on this argv — it would sit in /proc/<pid>/cmdline, readable by any
    # local user for the command's lifetime. It reaches the child two safer ways:
    # it's export'ed into this shell's environment (above) and persisted to the
    # app's 0600 .env (above), which docker compose auto-loads.
    if env "$var=$_dir" "$trust=1" \
           SYSIBLE_BASE_PATH="/$p/" sysiblectl "$p" "$CTL_BUILD_VERB"; then
      say "  $p is up."
    else
      FAILED="$FAILED $p"; say "  WARNING: $p did not come up — continuing (scroll up for the error)."
    fi
  done
fi

# ---- the gateway (FROM THIS CHECKOUT) ------------------------------------
if [ "$WANT_GW" -eq 1 ]; then
  say
  say "============================================================"
  say " SLOP gateway — the single front door (this repo: $HERE)"
  say "============================================================"
  if env SYSIBLE_SLOP_DIR="$HERE" SYSIBLE_INTEGRATED="$INTEGRATED" \
       sysiblectl slop "$CTL_BUILD_VERB"; then
    say "  SLOP gateway is up."
  else
    FAILED="$FAILED slop-gateway"; say "  WARNING: the SLOP gateway did not come up (scroll up for the error)."
  fi
fi

if [ -n "$FAILED" ]; then
  say
  say "Finished WITH PROBLEMS — these did not come up:$FAILED"
  say "Inspect with 'sysiblectl status'; the errors above are usually network, DNS, or a Docker build."
  # EXIT NON-ZERO. Printing the problem and returning 0 is how a caller comes to
  # report the opposite of what happened.
  #
  # On the first real boot of a Server ISO, every app image build failed on DNS,
  # this block printed "Finished WITH PROBLEMS -- these did not come up:
  # slop-gateway" -- and then exited 0. install-sysible tests only that exit
  # code, so the very next lines of the same log read "Sysible SLOP gateway is
  # up." Nothing was up. Had the unit's timeout not fired later for an unrelated
  # reason, the whole first boot would have been recorded as a success with no
  # platform on the machine.
  #
  # A human reads the text. Every caller reads the exit code, so the exit code
  # is the part that has to be true.
  exit 1
fi
