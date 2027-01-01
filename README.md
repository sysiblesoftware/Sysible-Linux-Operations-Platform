# Sysible Linux Operations Platform (SLOP)

**One front door for the Sysible suite.** SLOP unifies the six Sysible apps —
**Controller** (fleet management), the **Engineering Platform / SLEP** (infra
automation), **Connect** (browser terminals), **Flashback** (backup and
restore), **Baseline** (configuration enforcement) and the **Visualizer**
(architecture diagrams, activity and logs) — behind a single origin, a single
TLS story, and a branded portal, without changing the apps themselves.

> **Something not working?** [Troubleshooting](docs/TROUBLESHOOTING.md) — keyed on the message you actually saw, per product.
Everything is addressed by **path** (`/controller` `/slep` `/connect`
`/flashback` `/baseline` `/visualizer`), so SLOP
is reachable by the server's **raw IP** — no subdomains, no DNS, no `/etc/hosts`.

It's the **CE SLOP** download: instead of standing up and bookmarking six
separate consoles on six ports, you run the apps and put SLOP in front.

> **The apps are in this repository.** Controller, SLEP and Connect live under
> `apps/`; Flashback, Baseline, the Visualizer, the IdP and the updater are
> top-level directories of this repo. One
> checkout builds the whole platform at one commit — see
> [`apps/README.md`](apps/README.md) and [`docs/INTEGRATED.md`](docs/INTEGRATED.md).
> It is behind a compose profile, so a plain `docker compose up -d` is still
> exactly what it was; a fresh host takes it with `sudo sysiblectl first-run`.
> The standalone repositories are publish targets now: `tools/publish-app` sends
> a finished change out to one.

```
                      ┌─────────────────────────────┐
   https://<host>/  → │   SLOP gateway (Caddy) +     │
                      │   portal landing / nav       │
                      └──────────────┬──────────────┘
     /controller/  /slep/  /connect/   /flashback/  /baseline/  /visualizer/
           │         │         │             │           │           │
     Controller   SLEP     Connect       flashback    baseline   visualizer
       :8800      :8810     :8700          :8080        :8080       :8080
     └────── on the host, unchanged ──────┘└───── containers in this repo ────┘
```

Controller, SLEP and Connect sit behind compose's `integrated` profile, so a
plain `docker compose up -d` brings up the gateway, the IdP, the updater and the
three newer apps, and leaves a host that already runs the original three the old
way exactly as it was.

## What it gives you

> **First sign-in is `admin` / `sysible`.** That is the shipped default and it is
> public — change it at `/account` the first time you sign in. For a host
> reachable from outside, set `SLOP_ADMIN_PASSWORD=random` before the first run:
> a password is generated into `$SLOP_DATA_DIR/initial-password` (mode `0600`)
> and never written to the container log.

- **One URL + one portal** — a branded landing page with a card per app and a
  **live health dot** for each, so you see at a glance what's up.
- **One TLS front door** — Caddy terminates HTTPS for the single origin (internal
  CA by default, with the server's IP in the cert, or bring real certs).
- **Real unified single sign-on** — SLOP ships its own identity provider: you sign
  in **once** at the portal and reach all six apps with no second login. SLOP
  owns the accounts, roles, and **password resets for all of them** (self-service at
  `/account`, superuser management at `/admin`). The gateway proves your identity
  to each app with a shared secret, so a client can't forge it (see
  [docs/SSO.md](docs/SSO.md)).
- **Apps still run as themselves** — each is its own container on its own port; SLOP
  reverse-proxies to them, and each keeps its own native login for direct,
  non-gateway access (SSO trust is on only behind the gateway).

## Requirements

SLOP runs everything in containers, so the host needs very little — and
`install.sh` bootstraps the two tools it depends on if they're missing:

**Host (to run SLOP):**
- **Docker Engine** + the **Compose v2** plugin — runs the gateway, the IdP, the
  updater, Flashback, Baseline and the Visualizer, and (via the installer)
  Controller, SLEP and Connect. **`install.sh` installs Docker for you** if
  it's absent (Docker's official convenience script, with a distro-package
  fallback), then enables and starts the daemon.
- **git** — `install.sh` clones each app from its own official repo, and installs
  git too if it's missing.
- **root / sudo** — to install Docker, bind ports 80/443, and drive the daemon
  (the installer re-execs itself with `sudo` if you don't start as root).
- **Ports 80 and 443** free on the host (the single front door).
- **Outbound network** the first time only — to clone the app repos and pull the
  base images (`caddy:2-alpine`, `python:3.12-slim`, and each app's build deps).
- **No DNS or `/etc/hosts`** needed — and nothing to configure. SLOP answers on
  443 for whatever IP this host has; reach everything at `https://<server-ip>/`.

That's it — no Python, Node, or database on the host. Each piece pins its own deps:

- **IdP** (`idp/`) — Python, in `idp/requirements.txt` (FastAPI + uvicorn +
  python-multipart; everything else is stdlib). Installed **inside** its container.
- **Gateway** — the stock `caddy:2-alpine` image; config is `gateway/Caddyfile`.
- **Flashback, Baseline, the Visualizer and the updater** — each has its own
  `requirements.txt` in this repo, installed inside its own container.
- **Controller, SLEP and Connect** — each brings its own dependencies; the SLOP
  installer builds them from `apps/`, or clones them on a host that runs them
  the old way.

## Quick start

One command from this repo stands up the **whole stack** — Controller, SLEP,
Connect, Flashback, Baseline and the Visualizer as containers, with the SLOP
gateway and its IdP in front of them:

```sh
# 1. Optional: only the SSO secret + app upstreams live here — there is NO domain.
#    install.sh generates the secret for you, so you can skip this entirely.
cp .env.example .env

# 2. Install everything (installs Docker + git if missing, plus sysiblectl):
sudo sysiblectl first-run         # a fresh host: EVERYTHING, one checkout
#   ...from this checkout, before anything is on your PATH:
#   sudo ./deploy/sysiblectl first-run
#
#   Other shapes, if you want only part of it:
#   sudo ./install.sh apps        # only Controller + SLEP + Connect
#   sudo ./install.sh gateway     # only the gateway + IdP (apps already running)

# 3. Open the portal at this host's IP — no domain, no subdomains, no DNS:
open https://<server-ip>/
```

`first-run` is the one command a new box needs. It passes `--integrated`, the
one-checkout profile that `docs/INTEGRATED.md` documents under "A fresh host":
the Controller, SLEP and Connect are built from `apps/` in this repository, at
one commit, rather than cloned from three repositories at three commits. A plain
`sudo ./install.sh` does **not** pass it, so a new host that followed this README
got the older layout unless it knew to add a flag.

On a host that is already running the three apps the old way, `first-run`
refuses and points at `sudo ./tools/migrate-to-integrated`, which moves the data
first. Their container names and ports are taken, and switching by surprise is
how a Controller database goes missing.

Afterwards everything is managed through the unified `sysiblectl`
(`sysiblectl status | update all | logs …`). Already have the apps running and
only want the front door? Use `sudo ./install.sh gateway`.

**To pick up a new release, use `sysiblectl slop update`** — not a bare
`git pull && docker compose up -d --build`. The gateway is the stock Caddy image
with a *bind-mounted* Caddyfile, so `up --build` rebuilds the other services and
leaves Caddy running the config it started with: a Caddyfile the pull just
brought in sits on disk, unloaded, and the front door keeps serving the previous
one. `sysiblectl` validates the new config, loads it, proves the deny path still
fires, and waits for :443 to actually answer before it reports success.

TLS is Caddy's **internal CA** by default (self-signed, like the apps today) — your
browser warns once; trust the CA or proceed. To stop the warning, install a real
certificate in **Administration · TLS**: SLOP terminates TLS for the whole
platform, so that is the only certificate a browser ever judges. Public ACME and
the by-hand route are in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Layout

| Path | What |
|---|---|
| `install.sh` | The installer `sysiblectl first-run` drives: the six apps + this gateway + IdP. Generates the SSO shared secret into `.env`. |
| `docker-compose.yml` | The front door: the gateway (Caddy) + the IdP service. |
| `idp/` | The identity provider — the user store, login, `/account`, and `/admin` (accounts + password resets). Python deps in `idp/requirements.txt`; tests in `idp/tests/`. |
| `gateway/Caddyfile` | Reverse-proxy on ONE origin: portal at `/`, the apps under `/controller` `/slep` `/connect` (prefix-stripped), TLS, health proxying, and the SSO `forward_auth` + shared-secret enforcement. |
| `portal/` | The branded landing page (app cards + live health + signed-in user chip + light/dark). |
| `.env.example` | `SYSIBLE_SSO_SHARED_SECRET`, the first-run admin, and the three upstream `host:port`s. (No domain — SLOP serves on whatever IP the host has.) |
| `docs/ARCHITECTURE.md` | Design, routing, TLS options. |
| `docs/SSO.md` | The shipped single-sign-on architecture (SLOP as the identity provider). |

## Editions

- **CE SLOP** (this repo) fronts the CE apps.
- **EE SLOP** will front the Enterprise builds (PostgreSQL Controller, HA) with
  the same gateway/portal and real single sign-on. The gateway config is
  edition-agnostic — only the upstreams and the auth backend differ.
  TOTP multi-factor sign-in and hashed recovery codes are **not** among the
  differences any more: they ship in this CE IdP (`idp/totp.py`,
  `idp/security.py`).

## License

Sysible Linux Operations Platform is released under the **MIT License** — see [LICENSE](LICENSE).
