# Troubleshooting Sysible SLOP

Every entry here is a fault that actually happened on a real host, with the
message as it appeared. They are grouped by what you were doing, and keyed on
**what you saw**, because that is what you have when something goes wrong.

Per-product guides: [Controller](../apps/controller/docs/TROUBLESHOOTING.md) ·
[SLEP](../apps/slep/docs/TROUBLESHOOTING.md) ·
[Connect](../apps/connect/docs/TROUBLESHOOTING.md)

---

## Triage: five commands

Run these before reading further. Most faults are identified by one of them.

```bash
sysiblectl status            # every product: container state + console probe
sysiblectl verify            # the host itself: network, DNS, runtime, tooling
sysiblectl certs             # the Controller's TLS cert vs every pinned copy
docker compose ps            # from the checkout, if status is unclear
sysiblectl logs slop 400     # one product at a time ('logs all' is refused)
```

`sysiblectl` takes `<command> <target>`, in either order, and a target you named
is never widened to the whole fleet. With no target at all, the command applies
to every product.

---

## Installing

### `install.sh` finished but something is not running

```
Finished WITH PROBLEMS — these did not come up: slop-gateway
```

That is the installer telling the truth, and it exits non-zero when it says it.
Treat a non-zero exit as a failed install even if most of the output looked
fine. Find the one that did not come up with `sysiblectl status`, then
`sysiblectl logs <product> 400`.

Do not re-run `install.sh` to "fix" it — it will reach the same state. Fix the
named product, then `sysiblectl start`.

### The installer stopped and pointed at a generic docs URL

SLOP installs on a stock Rocky or Ubuntu, not only on a Sysible ISO. If the
installer stopped early on a supported host, read the line immediately above the
docs URL: it names the package manager or prerequisite it could not satisfy.
That is the actionable half; the URL is the fallback.

### An airgapped host cannot finish

A host with no network cannot update from source, and SLOP says so rather than
pretending. On such a host:

- every image must already be present — `sysiblectl start` will start what is
  built and will not try to build;
- `update` and `rebuild` need a reachable registry and PyPI, so they do not
  work there at all;
- restarting the stack does **not** make an offline install complete. If advice
  anywhere suggests it does, that advice is stale.

---

## Bringing it up

### The portal's status dots are all grey — "SLOP isn't coming up"

Grey is "no verdict yet", not "down". If they stay grey, the portal could not
reach the apps to ask. Check the gateway first, not the apps:

```bash
sysiblectl status slop
sysiblectl logs slop 200
```

A platform that is running perfectly well shows every app down when the gateway
is misconfigured — see the next entry, which is the usual cause.

### Every app reports down, but the containers are healthy

The gateway must be pointed **at** the apps, not merely told they exist. After a
migration to the integrated profile, the gateway can still be dialling
`host.docker.internal:8800` while the app is now a service on the compose
network. Nothing is listening there, so every app reads as down.

```bash
docker exec sysible-flashback printenv SLOP_CONTROLLER_UPSTREAM   # expect controller:8800
docker compose -f docker-compose.yml -f docker-compose.integrated.yml config | grep -A2 UPSTREAM
```

Every dialler needs the override, not just the gateway: the gateway, Flashback,
Baseline and the Visualizer all reach the Controller. If one of them still
carries a `host.docker.internal` upstream, that service alone will report the
Controller as down.

### Half the platform is invisible after an edit to `.env`

A `.env` that lost `SYSIBLE_INTEGRATED` makes the integrated compose profile
inactive, and the apps it selects simply do not appear. The update path repairs
this on a host that has no flag, but if you are mid-diagnosis:

```bash
grep SYSIBLE_INTEGRATED .env        # absent or empty is the fault
```

### An app's console is also reachable directly on the network

Behind SLOP, only the gateway should be published. If an app's own port answers
from another machine, its compose is publishing on every interface instead of
loopback. This is a real exposure, not a cosmetic one: the app's own console
does not require the gateway's SSO.

---

## Updating

### `sysiblectl update all` sits forever at a password prompt

```
Username for 'https://github.com':
```

Git is waiting on a credential with no terminal to answer on. SLOP now refuses
to stop and ask, but if you meet this on an older build, the cause is a checkout
with no usable credential helper. Look for an injected header:

```
[http "https://github.com/"]
    extraheader = AUTHORIZATION: basic <base64>
```

A stale or revoked token there fails in a way that looks like an interactive
prompt. Remove or refresh it. Public repositories need no credential at all —
"everything is public, why is it asking for a password" is the right question,
and the answer is that something configured one.

### The update reported success and nothing changed

Two distinct faults produce this:

**The build did not become the running container.** Compose can report
`Container x  Running`, exit 0, and leave the container on the old image. Check
what is actually running against what was built:

```bash
docker inspect <container> --format '{{.Image}}'
docker image inspect <tag> --format '{{.Id}}'
```

Either alone tells you nothing — which is precisely why either alone was what
got looked at. `update` now compares them and re-creates when they differ.

**The update did not reach the vendored apps.** Reported as "I don't see any
difference", with Software & services saying `Up to date at <sha>` — the commit
just pushed — while the apps ran older code. The checkout advanced; the images
were not rebuilt from it. `sysiblectl update slop` covers the platform's own
apps; the three products are separate targets.

### The build fails with "Temporary failure in name resolution"

```
WARNING: Retrying ... [Errno -3] Temporary failure in name resolution
ERROR: Could not find a version that satisfies the requirement fastapi==0.139.0
       (from versions: none)
```

`from versions: none` means pip never reached the index, so the pinned versions
are not in question. **A build resolves names in a container, and the host and a
container can differ.** `git pull` succeeding proves nothing about the build.

```bash
getent hosts pypi.org                                    # the host
docker run --rm python:3.12-slim getent hosts pypi.org   # a container
```

If the host answers and the container does not: `/etc/resolv.conf` names
systemd-resolved's stub on `127.0.0.53`, which inside a container *is* the
container, so the daemon discards it and substitutes a public resolver this
network may not route.

```bash
sudo systemctl restart docker        # first: a daemon holding stale resolvers
cat /run/systemd/resolve/resolv.conf # the real upstreams
echo '{"dns": ["<addr1>", "<addr2>"]}' | sudo tee /etc/docker/daemon.json
sudo systemctl restart docker
```

Do not edit `/etc/resolv.conf` — systemd-resolved rewrites it by rename. Set the
resolver where it is configured.

Current builds refuse before buildkit rather than after, and print this
diagnosis with your own upstreams filled in. `SYSIBLE_SKIP_REGISTRY_CHECK=1`
skips the check if you have a local mirror.

### The build cannot reach Docker Hub

```
This host cannot reach Docker Hub (auth.docker.io).
```

Same class, different host. A build pulls its base images from there. If the
images are already present and you are deliberately offline, skip the probe:

```bash
sudo SYSIBLE_SKIP_REGISTRY_CHECK=1 sysiblectl start slop
```

### The update could not resolve the git host

SLOP names which resolver failed rather than blaming the checkout. Nothing in
the checkout needs fixing: no upstream, local edit or detached HEAD is involved.
Every `docker build` after it would fail the same way, for the same reason.

### A self-update failed with only an exit code

The updater now reports what git said. If you are on a build that does not,
`sysiblectl logs slop 400` carries the git output.

### The console said "a few seconds" and then reconnected for minutes

```
SLOP is restarting itself. This console is part of what is being updated,
so it drops out for a few seconds and comes back on its own.
Reconnecting… (attempt 97)
```

Updating SLOP takes **minutes**, not seconds. An operator told "seconds" who
watches six minutes pass reasonably concludes it has hung and intervenes, which
is the actual harm. Attempt 97 with the page still reconnecting is normal for a
full platform update. Let it finish; interrupting mid-recreate is what leaves a
half-updated stack.

### An update is running and the page shows nothing

Browsing Administration does not cost a round-trip to every git remote, so a
quiet page is not evidence of a stalled update. `sysiblectl status` is
authoritative.

---

## Signing in, roles and organizations

### "This account's roles are all granted within one organization"

The account holds grants, but every one of them is scoped to an organization,
and the app being entered does not take an organization into account. The grant
table being full is not a contradiction — scoped and unscoped grants are
different things, deliberately: "operator everywhere" and "superuser in Acme"
are two separate, legitimate grants.

Give the account a grant that is not org-scoped for the app it needs, or enter
an app that honours the organization dimension.

### A grant scoped to an organization does nothing

Historically the org dimension was computed nowhere and carried nowhere, so an
org-scoped grant resolved to no access at all — it failed closed, which is the
right direction but is invisible. SLEP now receives organization membership from
the IdP through the gateway. If a scoped grant still does nothing:

```bash
docker exec sysible-slop-gateway caddy validate --config /etc/caddy/Caddyfile
```

and confirm the gateway both strips `X-Sysible-Orgs` from the client request and
copies it from `/auth/verify`. An old gateway that does not carry the header at
all makes SLEP fall back to its own teams, which is a safe but stale answer.

### An SSO user signs in and every list is empty

SLOP owns identity; SLEP's tenancy is keyed on a username that exists locally.
An asserted identity with no local row saw every list empty and no superuser
could grant them anything. Accounts are provisioned on first request now. If you
see this, check the user has a row:

```bash
docker exec sysible-slep python -c "import backend.db as d; print(d.get_admin('<user>'))"
```

---

## Backup and restore

### The backup archive is world-readable

`sysiblectl backup` tarballs a data volume, and those volumes hold the SLEP
secrets vault, the database it encrypts, and the console's TLS key. Check what
you have already written:

```bash
ls -l *.tar.gz
chmod 600 <file>
```

Treat any archive written by an older build as sensitive material that has been
sitting readable.

### `backup` skipped a store

A product can own more than one volume. Confirm the archive contains what you
expect rather than trusting the exit code:

```bash
tar tzf <file> | head -40
```

See [BACKUP_RESTORE.md](../apps/controller/docs/BACKUP_RESTORE.md).

---

## Flashback (configuration capture)

### A capture sits at "capturing…" and never finishes

A capture that stopped must stop saying "capturing…". Older builds had no
`failed` state at all, so every give-up path returned a string into the agent's
own log and the console kept showing progress. The usual cause is a file that
changed or vanished between the walk and the upload.

```bash
journalctl -u sysible-agent -n 200
```

Current builds fail the restore point with a reason, re-hash on read, and drop
paths that vanished mid-capture.

### A restore point is refused

A host may only write its own restore points. A refusal naming another host is
the ownership check working — the `host_id` in the request body is ignored in
favour of the one the agent authenticated as.

### A decommissioned host is still on the list

The host list is stored history **plus** the Controller's enrolled agents, so
disenrolling a machine removes it from the second half and leaves it in the
first — with everything it ever captured. Open the host and press **Forget this
host**: its config history, its restore points and the bytes nothing else shares
go with it. Content shared with another host is kept, which on a fleet of
identical machines is most of it.

The button appears only on a host the Controller no longer knows, and only when
the Controller answered. If it is missing on a host you have decommissioned,
check the Controller still lists the fleet — during an outage every host would
look abandoned, so the console declines to guess.

Removing a host that is **still enrolled** is refused, and the refusal is the
point: it would delete the backups and leave the host on the list, because the
next capture puts it straight back. Disenroll it first — SLEP's `decom` step
does that for you.

---

## Baseline (declared state)

### A host reports nothing and has no states

Salt is a prerequisite on every managed host, and for a long time nothing said
so. A host without it now says so on its own page and can be fixed from there.

### A host shows "as declared" but is running an old version of the state

A host that ran an **older version** of a state is not "as declared". If the
console disagrees with the host, compare the state version the host last applied
with the current one before assuming drift.

### A decommissioned host is gone from every screen and still configured

Every screen here draws its hosts from the Controller's live fleet, so a
decommissioned machine disappears from all of them — while its assignments stay
in Baseline, where nothing rendered them, and `/api/agent/desired` still answers
them by host id. Nothing applies them while the host is gone; a host given the
same id later inherits and applies them.

**Hosts** now ends with a **Left over** section naming exactly those targets,
with the states each still has and a **Forget** button. Forgetting a target
removes its assignments only: its runs are kept, because they are the record of
what happened on it rather than part of what was declared for it.

Leftovers are shown only when the Controller answered — during an outage the
fleet reads as empty and every assignment in it would look abandoned.
`env:` targets are never leftovers: an environment is a target with no host by
design. To stop applying one state rather than all of them, use **Unassign**.

---

## Visualizer

### The SLEP feed looks truncated

The SLEP tab asks for as many runs as it intends to show and says so when there
are more. A short list is a short list, not a silently cut one.

---

## When you need to ask for help

Attach these, in this order. They answer most questions without a second round
trip:

```bash
sysiblectl status            > status.txt 2>&1
sysiblectl verify --json     > verify.json 2>&1
sysiblectl certs             > certs.txt 2>&1
sysiblectl logs <product> 500 > logs.txt 2>&1
git -C <checkout> log --oneline -5
docker compose -f docker-compose.yml -f docker-compose.integrated.yml config > compose.txt
```

Say which **command you ran** and which **product** it named. A target you named
is never widened, so `update controller` and `update` are genuinely different
events.
