# SLOP QA plan

Written to be executed, not read. Every claim it makes about the system has to
end in a test that fails when the claim stops being true — a finding with no
test is a note that rots, and "I checked it once" is not a guarantee anybody can
rely on six commits later.

## What is actually here

Measured, not remembered:

| Component | Python files | Test files | HTTP routes |
|---|---|---|---|
| idp | 21 | 17 | 37 |
| gateway | 3 | 3 | — (Caddyfile) |
| updater | 24 | 14 | 9 |
| baseline | 32 | 19 | 22 |
| visualizer | 15 | 8 | 8 |
| flashback | 26 | 16 | 40 |
| apps/controller | 265 | 187 | 257 |
| apps/slep | 94 | 70 | 157 |
| apps/connect | 30 | 17 | 23 |
| root (`tests/`) | — | 25 | — |

**553 HTTP routes, 376 test files.** Six apps are mounted behind the gateway:
`/controller`, `/slep`, `/connect`, `/flashback`, `/baseline`, `/visualizer`.

## The shape of the trust model

One origin. Caddy terminates TLS, serves the portal, and for every app route:

1. strips any client-supplied `X-Sysible-User`, `-Role`, `-Auth`, `-App`
2. asks the IdP `/auth/verify` (forward_auth), which answers 204 + identity
3. stamps the per-app shared secret `X-Sysible-Auth`
4. strips the mount prefix and proxies to the app

So each app's authentication is: *trust `X-Sysible-User`/`-Role` only when
`X-Sysible-Auth` matches my secret.* Everything below follows from that.

## Passes

Ordered by what a failure would cost, not by convenience.

### Pass 0 — baseline
Run every suite and record the numbers. Anything red before I touch it is
finding number one, not a thing to work around.

### Pass 1 — the trust boundary
The highest-cost failures live here.

- Can a request reach an app **without** the gateway and be believed? Every app
  that reads `X-Sysible-User` must refuse it without a valid `X-Sysible-Auth`.
- Is the secret per app or shared? Baseline has its own
  (`SYSIBLE_BASELINE_GATEWAY_SECRET`) and the others share one. A single shared
  secret means a flaw in any one app is one hop from forging identity in all of
  them — the Caddyfile already says so; check the code agrees.
- Spoofing: client-supplied identity headers must be stripped on **every**
  route, including the portal and any route added since.
- A fallback identity (`LOCAL_USER`/`LOCAL_ROLE`) must never be privileged by
  default, and must never apply when the gateway is in front.

### Pass 2 — route census
Mechanical and complete: enumerate all 553 routes and resolve each one's guard.
Flag every **mutating** route (POST/PUT/PATCH/DELETE/websocket) that has no
authentication dependency. This is the sweep that finds the one route somebody
added without the decorator.

### Pass 3 — injection and traversal
Where the platform shells out or touches paths with values that came from a
request:

- `virsh -c <uri>`, `ssh`, `git`, `docker`, `terraform`, `ansible`
- SLEP's IDE reads and writes project files — path traversal is the obvious
  risk and must be proven closed, not assumed
- anything interpolated into SQL, shell, HCL or YAML

### Pass 4 — the dependency graph
What talks to what, and what must not. Assert the **forbidden** edges, not just
the permitted ones: an app that gains a dependency it should not have is the
failure nobody notices.

### Pass 5 — reachability
An endpoint nothing calls does not exist; a button with no endpoint is worse.
Both directions, for every app — SLEP has already shipped one unreachable
feature this way.

### Pass 6 — improvement
Where something works but is worse than it needs to be, fix it. Only with a
test that would have failed before.

### Pass 7 — regression
Every suite, every time. A fix that breaks something else is not a fix.

## Rules for this sweep

1. **Prove it.** A finding needs a reproduction. "This looks wrong" is a lead,
   not a result.
2. **Every fix gets a test that fails without it.** Verified by reverting the
   fix and watching the test fail — not by assuming.
3. **Source presence is not behaviour.** The repeated near-miss in this codebase
   is a test asserting a symbol exists rather than that it is reached. Assert
   the behaviour.
4. **No guessing.** Where the answer depends on a library's or tool's real
   behaviour, run the tool.

## Findings

Each one proved by reproduction before it was called a finding, fixed with a
test that fails when the fix is reverted, and mutation-tested.

### Real defects, fixed

1. **Connect printed its first admin password into the container log.** "Shown
   once" is not once — `docker compose logs` replays it for as long as the
   service lives. The IdP had reached that conclusion earlier and left the
   reasoning in a comment; Connect was still doing what that comment calls
   wrong. Now a 0600 file and the path in the log.

2. **An RBAC demotion silently did nothing.** SQLite treats NULLs as DISTINCT in
   a UNIQUE index, so `ON CONFLICT DO UPDATE` never fired for an org-wide grant
   (`org_id IS NULL`) — the common case. A second row was inserted beside the
   first and `effective_role` kept picking the more privileged one. An
   administrator demoting a superuser got no error and a person who was still a
   superuser: an authorization bug that fails in the permissive direction and
   reports success.

3. **`sysiblectl backup` wrote the platform's keys world-readable.** The archive
   landed at 0644 holding SLEP's vault master key, the gateway's internal CA
   key, the operator's TLS key, the install API key and the per-host SSH keys.
   tar preserves the 0600 modes INSIDE the archive, which is the trap rather
   than the mitigation: extraction looks safe while the archive hands the vault
   key to any local user. The Controller's own backup_lib.py opens its archive
   0600 and says why in its header.

4. **Connect's login throttle could be dodged with one header.** It keyed on a
   single composite `"<ip>:<user>"` and took the ip from an unconditional read
   of X-Forwarded-For. Measured: 40 wrong passwords with a rotating header gave
   40 attempts and 0 lockouts, after which the correct password worked — an
   unlimited guess rate against the account that opens a root terminal on every
   host. Four other components had each independently written down why to
   throttle on something the caller cannot choose.

5. **The bootstrap password file outlived its purpose, differently in each
   component.** The IdP deleted it on sign-in and not on a password change;
   Connect deleted it on a change and not on sign-in — while printing "it is
   deleted the first time this account signs in", which was untrue. Both now do
   both.

6. **`sysiblectl update` stopped to ask for a GitHub password.** The ISO ships
   actions/checkout's dead CI token in `.git/config`, and git never falls back
   to anonymous while an Authorization header is configured — so every host
   built from an ISO authenticated against a PUBLIC repository with an expired
   credential and was asked for a username. A previous round's comment claimed
   the header was "stripped at build time"; nothing stripped it.

### Checked and sound — pinned, because nothing asserted it

* **The IdP's CSRF defence.** 23 of 23 mutating routes reach both an
  Origin/Referer check and a double-submit token, through three different
  helpers. Now asserted by replaying every registered route from a hostile
  origin and checking that no state moved.
* **SLEP's vault encrypts at rest.** A canary written through the API appears in
  no file in the data dir — not the database, not the write-ahead log.
* **The base-image SSRF guard** refuses the notations that hide an address
  (decimal, octal, IPv4-mapped-IPv6, userinfo), because it resolves through
  getaddrinfo rather than matching the string.
* **The terminal websocket** checks Origin before accept, takes identity only
  from the gateway under SSO, enforces a role floor, and gates a host shell on
  the session's ACTUAL kind rather than the requested one.
* **The other four password logins** each have an undodgeable key. An inventory
  test now requires any new one to name its own.

### What the sweep taught about its own method

Three of the six defects have the same shape: one component reaching a correct
conclusion and writing it down, and a sibling not having it. Every per-component
suite passed in each case, because each component was internally consistent.
That is the argument for cross-component tests, and four of them now exist.

Two near-misses were in the QA work itself, both instances of rule 3:

* a route census that read handler bodies reported 15 unguarded admin routes;
  all 15 were guarded one call away through a helper. Resolving the call graph
  gave zero.
* a test written to catch secrets in logs asserted that
  `_write_initial_password` was *present in the source*. Replacing its call with
  `where = None` left the definition in place, so the test passed while the
  password went to the log.

And one in the tooling: a mutation harness that restores a same-length edit
within the same second leaves a poisoned `__pycache__`, because the `.pyc`
header records the source mtime in whole seconds. The restored file then runs
mutated bytecode, which looked exactly like a real 0644 bug in code that said
0600.
