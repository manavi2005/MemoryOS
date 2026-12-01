#!/usr/bin/env bash
# setup_firecracker.sh: prepare a Linux VM to run Firecracker microVMs for the MemoryOS lab.
#
# Run it INSIDE the Linux VM (the Lima VM from lima-firecracker.yaml), as your normal
# user. It calls sudo itself where it needs root:
#
#     limactl shell fc-lab
#     bash validation/firecracker_lab/setup_firecracker.sh
#
# What it does. Everything it writes goes under $LAB_DIR (default /srv/fc-lab):
#   1. checks this is Linux, that /dev/kvm exists and answers, and that the tools it needs are installed
#   2. gives your user read/write access to /dev/kvm (setfacl, as in the Firecracker getting-started guide)
#   3. downloads the Firecracker release for this CPU from GitHub and checks its SHA-256
#   4. downloads a guest kernel and an Ubuntu 24.04 root file system from Firecracker's CI
#      bucket, found the same way the Firecracker getting-started guide finds them
#   5. adds the MemoryOS lab workload (guest_workload.sh) to the root file system as a
#      systemd service that starts at boot, and builds an ext4 disk image from it
#   6. writes $LAB_DIR/lab.env, which launch_microvms.sh reads
#
# Downloads, checked on 2026-11-30 for aarch64 (the script always prints what it fetches):
#   Firecracker v1.18.0 release tarball   about 7.1 MiB  (github.com/firecracker-microvm/firecracker/releases)
#   guest kernel vmlinux-6.18.62          about 19 MiB   (s3.amazonaws.com/spec.ccfc.min/firecracker-ci/...)
#   ubuntu-24.04.squashfs root file system about 92 MiB  (same bucket)
#
# Re-running is safe: downloads that already exist are reused (FORCE=1 downloads again),
# and the root file system image is always rebuilt, so edits to guest_workload.sh take effect.
#
# Settings (environment variables):
#   LAB_DIR=/srv/fc-lab      where everything goes
#   FC_VERSION=v1.18.0       pin the Firecracker release (default: the latest release)
#   CI_PREFIX=firecracker-ci/20261125-454a9e84e707-0/   pin the CI artifact set (default: the newest dated set)
#   KERNEL_SERIES=6.1        pick the newest kernel of this series (default: the newest kernel)
#   ROOTFS_SIZE=1G           size of the guest disk image
#   FORCE=1                  download again even if the files exist
#
# This script has not been run on the author's machine yet. Read each step's output.

set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
LAB_DIR=${LAB_DIR:-/srv/fc-lab}
FC_VERSION=${FC_VERSION:-}
CI_PREFIX=${CI_PREFIX:-}
KERNEL_SERIES=${KERNEL_SERIES:-}
ROOTFS_SIZE=${ROOTFS_SIZE:-1G}
FORCE=${FORCE:-0}

RELEASE_URL="https://github.com/firecracker-microvm/firecracker/releases"
S3="https://s3.amazonaws.com/spec.ccfc.min"

info() { printf '\n==> %s\n' "$*"; }
note() { printf '    %s\n' "$*"; }
die() {
  printf '\nERROR: %s\n' "$*" >&2
  exit 1
}

# Download URL to FILE unless FILE exists (or FORCE=1). Writes to FILE.part first,
# so an interrupted download is never mistaken for a finished one.
download() {
  local url=$1 out=$2
  if [ -s "$out" ] && [ "$FORCE" != 1 ]; then
    note "already downloaded: $out"
    return 0
  fi
  note "downloading $url"
  curl --fail --location --retry 3 --proto '=https' --proto-redir '=https' --tlsv1.2 --show-error --progress-bar \
    --output "$out.part" "$url" || die "download failed: $url"
  mv "$out.part" "$out"
}

# ---------------------------------------------------------------------------
info "1/6 Checking this machine"
# ---------------------------------------------------------------------------

[ "$(uname -s)" = Linux ] || die "this runs inside the Linux VM, not on macOS. First: limactl shell fc-lab"
[ "$(id -u)" -ne 0 ] || die "run this as your normal user, not with sudo; it calls sudo where it must"

ARCH=$(uname -m)
case $ARCH in
  aarch64 | x86_64) note "CPU architecture: $ARCH" ;;
  *) die "Firecracker supports aarch64 and x86_64 only; this machine is $ARCH" ;;
esac

# Firecracker's docs/kernel-policy.md validates host kernels 5.10, 6.1 and 6.18 with
# 4K pages only, and says other versions "might work". Ubuntu's kernel may not be one
# of those, so say so instead of failing.
note "host kernel: $(uname -r), page size $(getconf PAGESIZE) bytes"
case $(uname -r) in
  5.10.* | 6.1.* | 6.18.*) ;;
  *) note "note: Firecracker validates host kernels 5.10, 6.1 and 6.18 only; this one is not on that list" ;;
esac
[ "$(getconf PAGESIZE)" = 4096 ] ||
  note "note: Firecracker validates 4K-page host kernels only; this kernel uses $(getconf PAGESIZE)-byte pages"

if [ ! -e /dev/kvm ]; then
  die "/dev/kvm does not exist, so this VM cannot run Firecracker.
       On a Mac this means nested virtualization is not active in the Lima VM. Check:
         - the VM was created from lima-firecracker.yaml (vmType: vz, nestedVirtualization: true)
         - the Mac has an M3 or later chip and macOS 15 or later
         - 'sudo dmesg | grep -i kvm' inside the VM for the reason KVM did not start
       See 'Troubleshooting' in docs/validation/firecracker-lab.md."
fi
note "/dev/kvm exists: $(ls -l /dev/kvm)"

missing=()
for tool in curl tar sha256sum unsquashfs mkfs.ext4 truncate setfacl jq python3 grep sudo; do
  command -v "$tool" >/dev/null 2>&1 || missing+=("$tool")
done
if [ "${#missing[@]}" -gt 0 ]; then
  die "missing tools: ${missing[*]}
       Install them with:
         sudo apt-get update && sudo apt-get install -y acl curl jq squashfs-tools e2fsprogs python3
       (The Lima template's provisioning script installs these when the VM boots.)"
fi
echo "x" | grep -qP 'x' 2>/dev/null || die "grep does not support -P (PCRE); install GNU grep"
note "tools present"

# ---------------------------------------------------------------------------
info "2/6 Giving $USER access to /dev/kvm"
# ---------------------------------------------------------------------------

# The durable way is the kvm group. A setfacl entry alone does not last: on Ubuntu,
# systemd-logind rewrites /dev/kvm's access list whenever a login session starts or
# ends (every sudo call and every `limactl shell` is one), which removed the entry
# between the first and second microVM in this lab's first run.
if id -nG "$USER" | tr ' ' '\n' | grep -qx kvm; then
  note "$USER is in the kvm group"
else
  note "sudo usermod -aG kvm $USER   (takes effect in new login sessions)"
  sudo usermod -aG kvm "$USER"
  note "IMPORTANT: open a new shell before launching microVMs. On the Mac, Lima reuses one SSH"
  note "connection, so close it first: ssh -F ~/.lima/fc-lab/ssh.config -O exit lima-fc-lab"
fi
if ! { [ -r /dev/kvm ] && [ -w /dev/kvm ]; }; then
  note "sudo setfacl -m u:${USER}:rw /dev/kvm   (only for this session, so the checks below can run)"
  sudo setfacl -m "u:${USER}:rw" /dev/kvm
fi
[ -r /dev/kvm ] && [ -w /dev/kvm ] || die "still no read/write access to /dev/kvm"

# Ask KVM for its API version (ioctl KVM_GET_API_VERSION, 0xAE00). Linux has answered
# 12 since 2.6.22. Any answer means the kernel's KVM really works in this VM.
kvm_api=$(python3 -c '
import fcntl, os
fd = os.open("/dev/kvm", os.O_RDWR)
print(fcntl.ioctl(fd, 0xAE00))
' 2>&1) || die "/dev/kvm exists but does not answer: $kvm_api"
note "KVM answers: API version $kvm_api (expected 12)"

sudo install -d -o "$(id -u)" -g "$(id -g)" -m 0755 "$LAB_DIR"
mkdir -p "$LAB_DIR/bin" "$LAB_DIR/images" "$LAB_DIR/downloads" "$LAB_DIR/run" "$LAB_DIR/results"
DL="$LAB_DIR/downloads"

# ---------------------------------------------------------------------------
info "3/6 Firecracker"
# ---------------------------------------------------------------------------

if [ -z "$FC_VERSION" ]; then
  # GitHub redirects /releases/latest to /releases/tag/<version>.
  FC_VERSION=$(basename "$(curl -fsSLI -o /dev/null -w '%{url_effective}' "$RELEASE_URL/latest")") ||
    die "could not ask GitHub for the latest Firecracker release; set FC_VERSION=v1.18.0 to skip this"
fi
[[ "$FC_VERSION" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] ||
  die "unexpected Firecracker version '$FC_VERSION'; set FC_VERSION, for example FC_VERSION=v1.18.0"
note "version: $FC_VERSION"

tgz="firecracker-${FC_VERSION}-${ARCH}.tgz"
download "$RELEASE_URL/download/$FC_VERSION/$tgz" "$DL/$tgz"
download "$RELEASE_URL/download/$FC_VERSION/$tgz.sha256.txt" "$DL/$tgz.sha256.txt"
(cd "$DL" && sha256sum --check --status "$tgz.sha256.txt") ||
  die "SHA-256 of $DL/$tgz does not match $tgz.sha256.txt. Delete both files and run again."
note "SHA-256 matches the published checksum"

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
tar -xzf "$DL/$tgz" -C "$tmp"
fc_src="$tmp/release-${FC_VERSION}-${ARCH}/firecracker-${FC_VERSION}-${ARCH}"
[ -f "$fc_src" ] || die "the tarball does not contain release-${FC_VERSION}-${ARCH}/firecracker-${FC_VERSION}-${ARCH}; its layout may have changed"
install -m 0755 "$fc_src" "$LAB_DIR/bin/firecracker"
note "installed: $("$LAB_DIR/bin/firecracker" --version 2>&1 | head -1)"

# ---------------------------------------------------------------------------
info "4/6 Guest kernel and root file system (Firecracker CI artifacts)"
# ---------------------------------------------------------------------------

if [ -z "$CI_PREFIX" ]; then
  CI_PREFIX=$(curl -fsSL "$S3?list-type=2&prefix=firecracker-ci/&delimiter=/" |
    grep -oP '(?<=<Prefix>)firecracker-ci/[0-9]{8}-[^/]+/(?=</Prefix>)' | sort | tail -1) || true
  [ -n "$CI_PREFIX" ] || die "could not list the Firecracker CI bucket; set CI_PREFIX=firecracker-ci/20261125-454a9e84e707-0/"
fi
note "CI artifact set: $CI_PREFIX"

kernel_keys=$(curl -fsSL "$S3?list-type=2&prefix=${CI_PREFIX}${ARCH}/vmlinux-" |
  grep -oP "(?<=<Key>)(${CI_PREFIX}${ARCH}/vmlinux-[0-9]+\.[0-9]+\.[0-9]{1,3})(?=</Key>)") || true
if [ -n "$KERNEL_SERIES" ]; then
  kernel_keys=$(printf '%s\n' "$kernel_keys" | grep -F "/vmlinux-${KERNEL_SERIES}." || true)
fi
kernel_key=$(printf '%s\n' "$kernel_keys" | sed '/^$/d' | sort -V | tail -1)
[ -n "$kernel_key" ] || die "no guest kernel found under ${CI_PREFIX}${ARCH}/ (KERNEL_SERIES='$KERNEL_SERIES')"
kernel_name=$(basename "$kernel_key")
note "kernel: $kernel_key"
download "$S3/$kernel_key" "$DL/$kernel_name"
cp "$DL/$kernel_name" "$LAB_DIR/images/$kernel_name"

rootfs_key=$(curl -fsSL "$S3?list-type=2&prefix=${CI_PREFIX}${ARCH}/ubuntu-" |
  grep -oP "(?<=<Key>)(${CI_PREFIX}${ARCH}/ubuntu-[0-9]+\.[0-9]+\.squashfs)(?=</Key>)" | sort -V | tail -1) || true
[ -n "$rootfs_key" ] || die "no Ubuntu root file system found under ${CI_PREFIX}${ARCH}/"
rootfs_name=$(basename "$rootfs_key")
note "root file system: $rootfs_key"
download "$S3/$rootfs_key" "$DL/$rootfs_name"

note "The CI bucket publishes no checksums. SHA-256 of what was downloaded, for your notes:"
(cd "$DL" && sha256sum "$kernel_name" "$rootfs_name" | sed 's/^/      /')

# ---------------------------------------------------------------------------
info "5/6 Building the guest disk image with the MemoryOS workload"
# ---------------------------------------------------------------------------

[ -f "$SCRIPT_DIR/guest_workload.sh" ] || die "guest_workload.sh is not next to this script ($SCRIPT_DIR)"
build="$LAB_DIR/build"
sudo rm -rf "$build"
mkdir -p "$build"
# unsquashfs as root keeps the files' owners and modes (setuid binaries, root-owned /etc).
sudo unsquashfs -no-progress -d "$build/rootfs" "$DL/$rootfs_name" >/dev/null
root="$build/rootfs"

[ -e "$root/lib/systemd/systemd" ] || [ -e "$root/usr/lib/systemd/systemd" ] ||
  die "the root file system has no systemd, so the workload service cannot start at boot"
if [ -e "$root/usr/bin/python3" ]; then
  note "guest has python3: workloads use it to hold memory"
else
  note "guest has no python3: workloads fall back to head|tail (the leaky profile will not run)"
fi

sudo install -D -m 0755 "$SCRIPT_DIR/guest_workload.sh" "$root/usr/local/bin/memoryos-workload"
sudo tee "$root/etc/systemd/system/memoryos-workload.service" >/dev/null <<'UNIT'
[Unit]
Description=MemoryOS lab workload: memory use on a repeatable schedule
After=local-fs.target

[Service]
Type=simple
ExecStart=/usr/local/bin/memoryos-workload
Restart=always
RestartSec=5
# Keep the service running when the OOM killer takes one of its steps; the
# script logs the step as result=killed. (systemd's default would stop the unit.)
OOMPolicy=continue
# Send the log lines to the serial console, which Firecracker writes to serial.log.
StandardOutput=journal+console
StandardError=journal+console

[Install]
WantedBy=multi-user.target
UNIT
sudo mkdir -p "$root/etc/systemd/system/multi-user.target.wants"
sudo ln -sf /etc/systemd/system/memoryos-workload.service \
  "$root/etc/systemd/system/multi-user.target.wants/memoryos-workload.service"
note "installed /usr/local/bin/memoryos-workload and memoryos-workload.service (enabled)"

image="$LAB_DIR/images/rootfs.ext4"
rm -f "$image.tmp"
truncate -s "$ROOTFS_SIZE" "$image.tmp"
sudo mkfs.ext4 -q -d "$root" -F "$image.tmp" || die "mkfs.ext4 failed; try a larger ROOTFS_SIZE (now $ROOTFS_SIZE)"
mv "$image.tmp" "$image"
sudo rm -rf "$build"
note "guest disk image: $image ($ROOTFS_SIZE, sparse; launch_microvms.sh copies it per VM)"

# ---------------------------------------------------------------------------
info "6/6 Writing $LAB_DIR/lab.env"
# ---------------------------------------------------------------------------

{
  echo "# Written by setup_firecracker.sh on $(date -u +%Y-%m-%dT%H:%M:%SZ). launch_microvms.sh reads it."
  printf 'ARCH=%q\n' "$ARCH"
  printf 'FC_BIN=%q\n' "$LAB_DIR/bin/firecracker"
  printf 'FC_VERSION=%q\n' "$FC_VERSION"
  printf 'CI_PREFIX=%q\n' "$CI_PREFIX"
  printf 'KERNEL=%q\n' "$LAB_DIR/images/$kernel_name"
  printf 'KERNEL_KEY=%q\n' "$kernel_key"
  printf 'ROOTFS_BASE=%q\n' "$image"
  printf 'ROOTFS_KEY=%q\n' "$rootfs_key"
} >"$LAB_DIR/lab.env"
sed 's/^/    /' "$LAB_DIR/lab.env"

info "Done. Next: boot the microVMs"
note "bash $SCRIPT_DIR/launch_microvms.sh up 4"
