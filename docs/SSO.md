# Single sign-on — SLOP is the identity provider (CE)

Goal: sign in **once** and reach all six apps, with one set of accounts and one
place to manage passwords. In CE, **SLOP itself owns identity** — it ships a small
identity provider (IdP) with its own user store, the login page, and the account /
password-reset UI for every app. The gateway is the enforcement point; the six
apps trust the identity SLOP asserts and no longer show their own login.

This is implemented and shipped in CE. (EE swaps the IdP for enterprise SSO — see
the EE note at the end.)

## The pieces

```
  browser ──► Caddy gateway ──► app (Controller / SLEP / Connect)
                 │  forward_auth
                 ▼
             SLOP IdP  (idp/ service)  ── the one user store + login + resets
```

- **IdP** (`idp/`, a small FastAPI service): the user store (SQLite), `POST /login`,
  self-service `/account` (change your password), and superuser `/admin` (create /
  delete users, reset anyone's password, set roles). It issues a **host-only**
  session cookie `sysible_sso` (no `Domain=`). Because SLOP is ONE origin — the
  portal and all six apps share it, addressed by path — that single cookie rides
  every `/controller /slep /connect /flashback /baseline /visualizer` request,
  which is what makes it single sign-on rather than six logins. Host-only is also
  the only valid cookie on a raw IP.
- **Gateway** (`gateway/Caddyfile`): on every proxied request it asks the IdP
  "is this browser signed in?" (`forward_auth` → `GET /auth/verify`). A 2xx lets
  it through; a 401/403 redirects the browser to `/login?next=…`.

## The trust boundary (why a client can't forge identity)

On a successful `/auth/verify`, the gateway does three things before proxying to
the app:

1. **Strips** any client-supplied `X-Sysible-User` / `X-Sysible-Role` /
   `X-Sysible-Auth` — a browser must never be able to assert its own identity.
2. **Injects** the real identity from the IdP: `X-Sysible-User`, `X-Sysible-Role`
   (one of `superuser` / `operator` / `auditor`).
3. **Stamps** a shared secret `X-Sysible-Auth: $SYSIBLE_SSO_SHARED_SECRET`, proving
   the request came through the gateway.

Each app honors the asserted identity **only** when its trust flag is on **and**
`X-Sysible-Auth` matches its configured `SYSIBLE_SSO_SHARED_SECRET`. A client
hitting an app directly can't know the secret, so it can't spoof the headers; if
the secret is unset the apps **fail closed** (ignore the headers). `install.sh`
generates one strong secret and wires it into the gateway and all three apps.

## Gotcha: the deny path must be verified, not assumed

The gateway enforces sign-in in Caddyfile syntax, which means a config mistake can
turn the gate into a no-op that still adapts, still starts, and logs no warning.

Inside a `handle_response` block, the first argument of `redir` is an **optional
matcher**, so this silently does nothing:

```
handle_response @sso_bad {
    redir /login?next={uri} 302        # WRONG: matcher=/login?..., destination="302"
}
```

The 401 branch then matches no request, and forward_auth **falls through as though
the user were signed in** — the portal is served to anyone, and every app is
proxied with the shared secret attached but no identity, so the apps show their own
login again or refuse with "Not signed in.". Always write the explicit `*`:

```
handle_response @sso_bad {
    redir * /login?next={uri} 302
}
```

`gateway/tests/` pins this: a lint that requires an explicit matcher on every
directive inside `handle_response`, plus (when a `caddy` binary is present)
assertions on the adapted JSON that each 401 branch has no matcher and really does
redirect to `/login`. The one check worth doing by hand after any gateway change is
the simplest one:

```sh
curl -skS -o /dev/null -w '%{http_code} %{redirect_url}
' https://<server>/
```

with no session cookie. It must be `302 …/login?next=/`, never `200`.

## Per-app trust mode (all default OFF → standalone apps are unchanged)

| App | Trust flag | Role mapping | Notes |
|-----|-----------|--------------|-------|
| Controller | `SYSIBLE_WEBGUI_TRUST_SSO=1` | superuser→superuser, operator→sysadmin, auditor→auditor | The BFF provisions a backend account+token for the asserted user via the root-only API key (`POST /admin/sso-provision`); SLOP is authoritative for the account's role. |
| SLEP | `SLEP_TRUST_GATEWAY_AUTH=1` | superuser→superuser, operator→operator, auditor→viewer | Honored in `_session_or_401` + the read-only middleware; the BFF strips client `X-Sysible-*`. |
| Connect | `SYSIBLE_CONNECT_TRUST_GATEWAY_AUTH=1` | (no roles) any authenticated user is a full user | Applied on HTTP **and** the terminal websocket handshake. |

All three also read `SYSIBLE_SSO_SHARED_SECRET`. Turn a flag off (the default) and
the app keeps its own native login for direct, non-gateway use.

### Connect → Controller (same-host auto-attach)

In the all-in-one SLOP stack Connect **auto-attaches to the local Controller** — no
manual "log in to the Controller" step and no machine API key to provision. The
installer sets `SYSIBLE_CONNECT_CONTROLLER_URL` to the Controller's backend API
(`https://<host-LAN-IP>:9000`); Connect then authenticates to the Controller with the
**same `SYSIBLE_SSO_SHARED_SECRET`** it already holds. The Controller trusts that
shared secret on its fleet/read + terminal routes (`GET /agents`, `GET /remote/hosts`,
the terminal proxy) as an alternative to the machine API key — superuser-gated actions
still require an admin token on top. Use the Controller's service name / LAN address,
never `localhost` (Connect's SSRF guard blocks loopback). Leave the URL empty for a
standalone Connect, which keeps its manual "connect a Controller" (URL + key) flow.

## Accounts & password resets

Because the apps trust SLOP, there is effectively **one credential**. Manage it in
the portal:

- **Your password:** `https://<server-ip>/account`.
- **Everyone's accounts + resets (superuser):** `https://<server-ip>/admin` — add
  or remove users, set roles, and reset any user's password (which forces a change
  at their next login and drops their live sessions immediately).

### Signing in the first time

A fresh SLOP ships with one account:

| | |
|---|---|
| **Username** | `admin` |
| **Password** | `sysible` |

That default is public — change it at `https://<server-ip>/account` as soon as you
are in. `SLOP_MIN_PASSWORD_LEN` (10 by default) applies to the replacement, so it
has to be longer than the default it replaces.

To start from something that is not public, set `SLOP_ADMIN_PASSWORD` in `.env`
before the first run — either to a password of your own, or to the literal word
`random`, which generates one and writes it to `/data/initial-password` inside the
idp container at mode 0600. It is never written to the log (a container log is
replayed by `docker compose logs` to anyone who can read it, for as long as the
service lives), and it is deleted the first time that account signs in:

```
docker compose exec idp cat /data/initial-password
```

A generated password always forces a change at first login. The shipped default
does not; set `SLOP_ADMIN_FORCE_CHANGE=1` if you want it to.

`SLOP_ADMIN_USER` renames the bootstrap account. All three settings apply only on
the very first run, when the user table is empty — changing them later does
nothing, because the account already exists.

## CE limitations (hardened in EE)

- SLEP's per-org RBAC still keys off org membership: a gateway `superuser` bypasses
  org checks, but an `operator`/`auditor` who isn't a member of an org will hit the
  normal per-org checks for org-scoped features.
- The shared secret is a symmetric bearer between the gateway and the apps (not a
  signed, per-request assertion), and the gateway↔app hop is plain reverse-proxy.

## EE note

EE SLOP keeps this exact gateway seam but replaces the CE IdP with enterprise
identity: OIDC/SAML federation + MFA, signed per-request assertions carrying group
claims, fine-grained per-app RBAC, and mTLS on the gateway↔app hop. The apps' trust
mode is the same hook; only the assertion's issuer and strength change.
