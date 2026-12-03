#!/usr/bin/env bash
# Build a bootable Sysible Server qcow2 from a PUBLISHED Server ISO.
#
#   ./build.sh --iso /path/sysible-server-1.0.13-amd64.iso --version 1.0.13
#
# This consumes an ISO that already exists. It is NOT an iso.yml build and does
# not start one.
#
# HAS NEVER BEEN RUN. Written against the Server installer as it actually is
# (see README.md for the four things that had to be read out of it first), but
# this environment has no KVM and no ISO, so every step below is reviewed and
# none is tested. Expect to debug it the first time.
#
# How it avoids needing to rebuild the ISO: d-i's kernel and initrd are
# extracted from the image and QEMU boots THOSE directly, with the ISO attached
# as a CD so the installer still finds its package pool. The boot arguments then
# carry preseed/url, which overrides the file=/cdrom/preseed.cfg the ISO was
# built with. Nothing on the ISO is modified.
set -euo pipefail

ISO=""; VERSION=""; OUT="./out"; SIZE="20G"; RAM="2048"; CPUS="2"; ISO_SHA=""
while [ $# -gt 0 ]; do
    case "$1" in
        --iso) ISO="$2"; shift 2 ;;
        --version) VERSION="$2"; shift 2 ;;
        --out) OUT="$2"; shift 2 ;;
        --size) SIZE="$2"; shift 2 ;;
        --ram) RAM="$2"; shift 2 ;;
        --cpus) CPUS="$2"; shift 2 ;;
        --iso-sha256) ISO_SHA="$2"; shift 2 ;;
        -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
        *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
done
[ -n "$ISO" ] && [ -f "$ISO" ] || { echo "--iso must name a readable ISO" >&2; exit 2; }
[ -n "$VERSION" ] || { echo "--version is required; it names the output" >&2; exit 2; }

HERE="$(cd "$(dirname "$0")" && pwd)"
die() { echo "build.sh: $*" >&2; exit 1; }
need() { command -v "$1" >/dev/null 2>&1 || die "$1 is required but not installed${2:+ ($2)}"; }

need qemu-system-x86_64
need qemu-img
need virt-customize "libguestfs-tools"
need python3
need openssl
# One of these can read a file out of an ISO without mounting it (no root).
EXTRACT=""
for c in bsdtar 7z xorriso; do command -v "$c" >/dev/null 2>&1 && { EXTRACT="$c"; break; }; done
[ -n "$EXTRACT" ] || die "need one of bsdtar, 7z or xorriso to read the installer out of the ISO"

# VERIFY THE ISO FIRST. Building an image from the wrong bytes wastes an hour and
# produces something that looks right.
if [ -z "$ISO_SHA" ] && [ -f "$ISO.sha256" ]; then
    ISO_SHA="$(awk '{print $1; exit}' "$ISO.sha256")"
fi
if [ -n "$ISO_SHA" ]; then
    got="$(sha256sum "$ISO" | awk '{print $1}')"
    [ "$got" = "$ISO_SHA" ] || die "ISO sha256 mismatch: expected $ISO_SHA, got $got"
    echo "== ISO verified: $ISO_SHA"
else
    echo "== WARNING: no checksum for the ISO, so its integrity is unverified."
    echo "   Pass --iso-sha256, or put the digest in $ISO.sha256."
fi

WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT
mkdir -p "$OUT"

echo "== extracting the installer kernel and initrd ($EXTRACT)"
case "$EXTRACT" in
    bsdtar) bsdtar -C "$WORK" -xf "$ISO" install.amd/vmlinuz install.amd/initrd.gz 2>/dev/null || true ;;
    7z)     7z e -o"$WORK/install.amd" "$ISO" install.amd/vmlinuz install.amd/initrd.gz >/dev/null 2>&1 || true ;;
    xorriso) xorriso -osirrox on -indev "$ISO" \
               -extract /install.amd/vmlinuz "$WORK/install.amd/vmlinuz" \
               -extract /install.amd/initrd.gz "$WORK/install.amd/initrd.gz" >/dev/null 2>&1 || true ;;
esac
KERNEL="$WORK/install.amd/vmlinuz"; INITRD="$WORK/install.amd/initrd.gz"
[ -s "$KERNEL" ] && [ -s "$INITRD" ] || die \
    "could not find install.amd/{vmlinuz,initrd.gz} on the ISO. Server builds with
     --debian-installer live, so they should be there; list the ISO and check the
     path before changing anything else."

# The random password that only exists to get d-i past its own question. Never
# printed, never written anywhere but the preseed in this temp dir, which goes
# with the trap above. See README.md.
CRYPT="$(openssl passwd -6 "$(openssl rand -base64 33)")"
sed "s|@@SYSIBLE_BUILD_CRYPT@@|${CRYPT//|/\\|}|" "$HERE/preseed.cfg" > "$WORK/preseed.cfg"
grep -q '@@SYSIBLE_BUILD_CRYPT@@' "$WORK/preseed.cfg" && die "the crypt placeholder was not substituted"
unset CRYPT

PORT="$(python3 -c 'import socket;s=socket.socket();s.bind(("127.0.0.1",0));print(s.getsockname()[1]);s.close()')"
( cd "$WORK" && python3 -m http.server "$PORT" --bind 127.0.0.1 >/dev/null 2>&1 ) &
HTTPD=$!; trap 'kill $HTTPD 2>/dev/null || true; rm -rf "$WORK"' EXIT

DISK="$OUT/sysible-server-$VERSION.raw.qcow2"
qemu-img create -f qcow2 "$DISK" "$SIZE" >/dev/null
echo "== installing (this takes a while; QEMU is headless and answering for itself)"

# debconf/frontend=noninteractive is NOT optional and NOT belt-and-braces: the
# installer's own sysible-ask-tools does `db_fset sysible/tools seen false`
# before db_input, so preseeding that question does not make it pass by. With
# this frontend db_input no-ops and the template default is taken, which is the
# behaviour that script documents for itself.
ACCEL=()
[ -w /dev/kvm ] && ACCEL=(-enable-kvm -cpu host)
qemu-system-x86_64 "${ACCEL[@]}" \
    -m "$RAM" -smp "$CPUS" \
    -kernel "$KERNEL" -initrd "$INITRD" \
    -append "auto=true priority=critical debconf/frontend=noninteractive \
             preseed/url=http://10.0.2.2:$PORT/preseed.cfg \
             net.ifnames=0 console=ttyS0,115200n8 --- quiet console=ttyS0,115200n8" \
    -drive file="$DISK",if=virtio,format=qcow2,cache=unsafe \
    -drive file="$ISO",media=cdrom,readonly=on \
    -netdev user,id=n0 -device virtio-net-pci,netdev=n0 \
    -nographic -no-reboot \
    || die "the installer exited non-zero"

kill $HTTPD 2>/dev/null || true

echo "== locking the account and installing the first-boot credential step"
# OFFLINE, against the disk -- not from preseed/late_command, which there is only
# one of and which the ISO's own preseed is using for the bootloader work.
virt-customize -a "$DISK" \
    --mkdir /usr/lib/sysible \
    --upload "$HERE/firstboot-credentials:/usr/lib/sysible/firstboot-credentials" \
    --chmod 0755:/usr/lib/sysible/firstboot-credentials \
    --upload "$HERE/firstboot-credentials.service:/usr/lib/systemd/system/sysible-firstboot-credentials.service" \
    --mkdir /etc/sysible \
    --write /etc/sysible/credentials.wanted:sysible \
    --run-command 'systemctl enable sysible-firstboot-credentials.service' \
    --run-command 'passwd -l sysible' \
    --run-command 'rm -f /etc/ssh/ssh_host_*' \
    --run-command 'truncate -s 0 /etc/machine-id' \
    || die "virt-customize failed; the image is installed but NOT locked -- do not publish it"

# ssh host keys and machine-id are removed above on purpose: every clone of this
# image would otherwise share them, which breaks host-key trust for all of them
# at once and gives them the same DHCP identity. Both regenerate on first boot.

echo "== compacting"
FINAL="$OUT/sysible-server-$VERSION.qcow2"
qemu-img convert -O qcow2 -c "$DISK" "$FINAL"
rm -f "$DISK"
# In $OUT, so the digest file names the image the way sha256sum -c expects --
# a path baked in here would stop `sha256sum -c` working from anywhere else.
( cd "$OUT" && sha256sum "$(basename "$FINAL")" > "$(basename "$FINAL").sha256" )

cat > "$FINAL.provenance" <<EOF
image:      $(basename "$FINAL")
sha256:     $(awk '{print $1}' "$FINAL.sha256")
built:      $(date -u +%Y-%m-%dT%H:%M:%SZ)
from-iso:   $(basename "$ISO")
iso-sha256: ${ISO_SHA:-unverified}
builder:    $(uname -srm)
accel:      $([ ${#ACCEL[@]} -gt 0 ] && echo kvm || echo "tcg (no /dev/kvm — slow)")
note:       ships with NO credential; the account is locked until
            sysible-firstboot-credentials is answered on the console.
EOF

echo
echo "== done"
echo "   $FINAL"
echo "   $FINAL.sha256"
echo "   $FINAL.provenance"
echo
echo "Publish by copying all three into the artifacts 'files' volume at"
echo "  /srv/local/server/$VERSION/"
