# Sysible Server virtual images

Build a bootable `qcow2` of Sysible Server from a **published Server ISO**, with
no console attention, so a Server VM can be started from an image instead of
installed from scratch each time.

To be unambiguous, because this project has a hard rule about it: this consumes
an ISO that **already exists**. It is not an `iso.yml` build and does not start
one.

Status: **not yet run.** The preseed and the first-boot pair below are written
and reviewable; `build.sh` has never been executed — this environment has no KVM
and no Server ISO. Treat the script as a reviewed plan, not a tested tool.

## What had to be worked out first

Four things about the Server installer decide the shape of this, and all four
came out of reading it rather than assuming:

**1. The shipped preseed deliberately asks for the password.** In its own words:
*"this file deliberately preseeds NO password. The installer still prompts for
the user's password interactively, so no credential is baked into the image
(matches Sysible's 'no default credentials' hardening)."* An image build cannot
leave a question unanswered, so this is the one real decision here — see below.

**2. Partitioning is not preseeded at all.** No `partman` anywhere in
`live-build/`, so the installer asks. A build preseed has to answer it; that part
is ordinary.

**3. The installer's own questions re-ask themselves even when preseeded.**
`sysible-ask-tools` does `db_fset sysible/tools seen false` before `db_input`,
on purpose — *"Ask it even if debconf already considers it answered."* So
preseeding `sysible/tools` does **not** make it pass by, and an otherwise
perfect preseed would still stop there. The way through is the frontend, which
that same script documents: with a `noninteractive` frontend `db_input` no-ops
and `db_get` returns the template default. Hence `debconf/frontend=noninteractive`
in the boot arguments, and nothing else.

**4. cloud-init is not on the ISO.** `live-build/config/package-lists/sysible.list.chroot`
does not list it, and d-i's only apt source during an install is the ISO's own
pool — so a cloud-init-seeded image (how every other cloud image this platform
consumes gets its credentials) is **not buildable from a published ISO**. It
would need cloud-init added to that package list, which means a new ISO.

`open-vm-tools` and `qemu-guest-agent` *are* both shipped, so the image behaves
properly under VMware and KVM without anything added.

## The credential, which is the one real decision

A VM image has to answer the password question that the installer asks a human.
Three ways, and only one of them keeps the rule the shipped preseed is enforcing:

| | Keeps "no default credentials" | Buildable from a published ISO |
|---|---|---|
| Bake a documented password, force a change | **no** | yes |
| cloud-init seed (SSH key / user-data) | yes | **no** — see (4) |
| First-boot credential prompt on the console | yes | yes |

So this builds the third. A random password is generated per build, used only to
get d-i past its own question, and **never recorded anywhere** — not in the
image, not in the log, not in a variable that outlives the run. `late_command`
then locks the account outright and installs `sysible-firstboot-credentials`,
which prompts on the console at first boot with the same question the installer
asks. Until somebody answers it the image cannot be logged into at all, which is
the correct failure direction for an image that may be copied anywhere.

It also means the image is **not** a drop-in for an unattended fleet deployment.
If that is what you want, option 2 is the right one and it needs cloud-init on
the ISO first; say so and that becomes an ISO change to make deliberately.

## How the build gets its preseed onto a finished ISO

Without touching the ISO. The installer's kernel and initrd are extracted from
the image, and QEMU boots **those** directly with `-kernel` / `-initrd` /
`-append`, with the ISO attached as a CD so d-i still finds its pool. The boot
arguments carry `preseed/url=`, which overrides the `file=/cdrom/preseed.cfg`
the ISO was built with.

That is the whole reason this needs no ISO rebuild, and the reason it can be
pointed at any published release.

## Files

    preseed.cfg                 the build-only preseed — partitioning, locale,
                                the locked account, and late_command
    firstboot-credentials       the script late_command installs into the target
    firstboot-credentials.service   its unit, matching sysible-*-firstboot.service
    build.sh                    extract, boot, wait, convert, checksum, publish

## Still open

* Formats beyond `qcow2` (`vmdk`/OVA for ESXi, `vhdx` for Hyper-V). `qemu-img
  convert` makes them cheap; it is a question of what you want to support.
* Where it runs — CI or a KVM host. The script does not care; CI needs a runner
  with nested virtualisation or it falls back to TCG and takes a long time.
* How many Server versions to keep in `/local/server/`.
