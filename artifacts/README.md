# Sysible Artifacts — a local repository for images, so nothing is fetched twice

An Artifactory-shaped service for this platform's three kinds of large, boring,
repeatedly-downloaded thing:

| Job | What | Served as |
|---|---|---|
| 1 | **Container images** pulled from upstream (Docker Hub) | an OCI registry, pull-through |
| 2 | **Upstream cloud images** (Ubuntu, Rocky, openSUSE, Arch, Fedora) and release binaries | HTTP, cached + checksum-verified |
| 3 | **Sysible Server virtual images** — first-party, built here | HTTP, plus the registry for app images |

Status: **scaffold.** The design below is settled; the compose and configs are
real; the warm/verify CLI and the Server image build are stubs. Nothing has been
downloaded — populating this needs tens of gigabytes and belongs on the SLOP
host, not in a dev container.

The product name is yours to pick; the directory is descriptive on purpose.

## Why three pieces and not one

Artifactory is one product because it is a product. Here the three jobs have
genuinely different shapes, and forcing them into one component would cost more
than it saves:

* **A container image is content-addressed and the protocol knows it.** A
  registry in pull-through mode is the whole answer: it caches by digest, so
  correctness is free and there is no checksum list to maintain.
* **A cloud image is a 700MB file whose integrity is published separately**, in
  a `SHA256SUMS` next to it. Caching it is an HTTP concern; *verifying* it is
  not, and that verification is the part worth writing down. This platform
  already holds that line elsewhere — a pinned sha256 for `eza`, a verified
  PowerShell `.deb` — and this follows it.
* **A first-party Server image is produced, not fetched.** It needs a build, a
  version, and provenance. Nothing about caching helps.

## What runs

### 1. `cache` — pull-through for container images
`registry:2` with `proxy.remoteurl` set to Docker Hub. Chosen because every
container image this platform consumes is a Docker Hub official:

    python:3.12-slim   node:20-slim   node:22-slim   docker:27-cli

so one upstream covers all of it today. `registry:2` proxy mode is read-only by
design and takes one upstream per instance; if ghcr or quay ever appear, that is
another instance and another path, not a redesign.

### 2. `local` — first-party container images
A second, *plain* `registry:2`. Separate because pull-through mode cannot also
accept pushes — that is a property of the registry, not a configuration we
skipped. This is where the platform's own app images go, so a host can pull a
built image instead of rebuilding from source.

### 3. `files` — cloud images and Server images
nginx, doing two things that nginx is actually good at:

* `proxy_cache` in front of each upstream image host, with `slice` so a
  resumed or ranged download does not refetch the whole file. Chosen over Caddy
  deliberately: Caddy has no caching module in the base build, and the gateway
  already being Caddy is not a reason to make it do something it needs a plugin
  for.
* static serving of `/local/` — the first-party Server images, from a volume.

A terraform `libvirt_volume` or a `virt-install --location` takes a URL, so
these stay plain files. Putting a qcow2 in the registry as an OCI artifact is
possible and would please nobody holding a `virt-install` command.

## Pointing SLEP at it

    SYSIBLE_ARTIFACTS_URL=http://<slop-host>:8900

Set that on SLEP and the Terraform it generates takes its base images from here
instead of upstream. Unset, every project generates byte-identical Terraform to
what it does today -- this is opt-in, and nothing changes until you opt in.

**It must be reachable from the HYPERVISOR, not from SLEP.** `source` on a
`libvirt_volume` is a URL that libvirtd opens itself, on the hypervisor host, so
SLEP being able to reach the cache proves nothing about whether the build will
work. That is why the setting is a full base URL you choose rather than a flag:
only you know what that host can reach. `127.0.0.1` will pass every check SLEP
can make and then fail at apply time on the hypervisor.

A URL that is not one of the hosts below is left exactly as it is, so an operator
who pastes their own image URL is unaffected. Rewriting is idempotent -- a saved
spec comes back through it on the next generate and does not nest.

Covered: Ubuntu, Debian, Arch, Rocky, AlmaLinux, CentOS, Fedora, openSUSE, and
HashiCorp releases. That is every image host SLEP's picker offers; a test asserts
the two lists against each other, and against the locations nginx actually
serves, because a rewrite to a path the cache does not front is a 404 at apply
time, on the hypervisor, half way through a build.

## Decisions already made, and why

**Checksums are not optional and not inferred.** `catalog.yaml` names, per
image, the upstream URL *and* the URL of the checksum file that upstream
publishes. The CLI fetches both and compares. An image with no published
checksum is not added to the catalog — "download it and hope" is what this
service exists to stop repeating, not something to automate.

**The cache is not a mirror.** Nothing here claims to be a complete copy of
upstream, and nothing expires on a schedule a release could outlive. Entries are
warmed on demand (`sysible-artifacts warm`) and kept until evicted by size.

**It does not front the gateway's SSO.** These are large binary fetches made by
machines — terraform, docker, virt-install, an installing host — not by browsers
with sessions. It listens on the host, reachable on the LAN, read-only for
anonymous pulls and authenticated for pushes to `local`. Routing it through
`forward_auth` would break every one of those clients for no gain.

## Open — yours to decide

1. **Where it lives.** Scaffolded here as a SLOP service beside `gateway/` and
   `flashback/`, which is where the compose conventions are. It could equally be
   its own repository; it has no code-level coupling to the platform.
2. **Whether the Server VM images are built in CI or on a host.** CI is
   reproducible and public; a host with KVM is faster and keeps a 2GB artifact
   off the runner. This matters more than it sounds: see below.
3. **Which formats** the Server image ships in — `qcow2` alone, or also `vmdk`
   / OVA for ESXi and `vhdx` for Hyper-V. `qemu-img convert` makes the others
   cheap, so this is a question about what you want to support, not effort.
4. **Retention.** How many Server versions to keep, and how much disk the
   upstream cache may use before it evicts.

## The Server virtual images — scaffolded, NOT wired to run

Building one means booting the **already-built** Sysible Server ISO unattended
and capturing the resulting disk. To be unambiguous, because this repository has
a hard rule about it: that is *not* an `iso.yml` build and does not trigger one.
It consumes a release ISO that already exists.

The shape, once you have chosen (2) above:

1. take a published Server ISO by version
2. boot it under QEMU with an autoinstall seed, no console attention
3. let it install, shut down cleanly
4. `qemu-img convert -c` the disk, record its sha256 and the ISO it came from
5. publish to `files` as `/local/server/<version>/sysible-server-<version>.qcow2`

Step 2 is the only part with real work in it, and it is the same autoinstall
path the installer already supports. Nothing in this directory runs it yet.
