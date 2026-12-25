#!/usr/bin/env bash
# Linux only: gives Docker its own fixed amount of disk, so that images, caches and jobs
# can never fill the disk the machine boots from. Everything Docker keeps goes into one
# file of that size, with its own file system, mounted at every start.
#
#   sudo scripts/limit-docker-disk.sh 800      800 GB
#
# What it does: stops Docker, creates /var/lib/docker-disk.img, copies /var/lib/docker and
# /var/lib/containerd into it, mounts it in their place (in /etc/fstab), makes Docker wait
# for the mounts, and starts Docker. The old folders are kept as *.before-limit; delete them
# yourself once everything works. Run it once, while no jobs are running.
# On a machine you install from scratch, a separate partition does the same without a file.
set -euo pipefail
fail() { echo "[disk] $*" >&2; exit 1; }
say() { echo "[disk] $*"; }

SIZE="${1:-}"
IMG=/var/lib/docker-disk.img
MNT=/srv/docker-disk
DIRS=(docker containerd)

[ "$(uname -s)" = Linux ] || fail "This script is for Linux."
[ "$(id -u)" = 0 ] || fail "Run it with sudo."
[[ "$SIZE" =~ ^[1-9][0-9]*$ ]] || fail "Usage: sudo $0 <size in GB>"
for c in systemctl fallocate mkfs.ext4 mountpoint; do command -v "$c" >/dev/null || fail "$c is missing."; done
[ ! -e "$IMG" ] || fail "$IMG exists already: Docker's disk was limited before."
grep -q "$MNT" /etc/fstab && fail "/etc/fstab already mentions $MNT."
for d in "${DIRS[@]}"; do
  mountpoint -q "/var/lib/$d" && fail "/var/lib/$d is already a mount of its own."
  [ ! -e "/var/lib/$d.before-limit" ] || fail "/var/lib/$d.before-limit exists; move it away first."
done
if grep -qs '"data-root"' /etc/docker/daemon.json; then
  fail "Docker keeps its data elsewhere (data-root in /etc/docker/daemon.json); limit that disk instead."
fi
fs="$(stat -f -c %T /var/lib)"
[ "$fs" = "ext2/ext3" ] || [ "$fs" = xfs ] || fail "/var/lib is on $fs; this needs ext4 or xfs. Use a partition."
free_gb=$(( $(df --output=avail -B1 /var/lib | tail -n 1) / 1000000000 ))
used_gb=$(( ( $(du -sxB1 /var/lib/docker /var/lib/containerd 2>/dev/null | awk '{s += $1} END {print s + 0}') ) / 1000000000 ))
[ $((free_gb - SIZE)) -ge 20 ] || fail "Only $free_gb GB is free: choose at most $((free_gb - 20)) GB, so that 20 GB stays free."
[ $((SIZE - used_gb)) -ge 10 ] || fail "Docker already uses $used_gb GB: choose at least $((used_gb + 10)) GB."

say "Stopping Docker"
systemctl stop docker.socket docker containerd 2>/dev/null || true
systemctl is-active --quiet docker && fail "Docker didn't stop."

undo() {
  set +e
  say "Something failed: putting everything back" >&2
  for d in "${DIRS[@]}"; do
    mountpoint -q "/var/lib/$d" && umount "/var/lib/$d"
    if [ -e "/var/lib/$d.before-limit" ]; then rmdir "/var/lib/$d" 2>/dev/null; mv "/var/lib/$d.before-limit" "/var/lib/$d"; fi
  done
  mountpoint -q "$MNT" && umount "$MNT"
  rm -f "$IMG"
  [ -f /etc/fstab.before-limit ] && mv /etc/fstab.before-limit /etc/fstab
  rm -f /etc/systemd/system/{docker,containerd}.service.d/limit-disk.conf
  systemctl daemon-reload
  systemctl start containerd docker
  exit 1
}
trap undo ERR

say "Creating $IMG ($SIZE GB)"
fallocate -l "${SIZE}000000000" "$IMG"
chmod 600 "$IMG"
mkfs.ext4 -q -m 0 -F "$IMG"
mkdir -p "$MNT"
cp -p /etc/fstab /etc/fstab.before-limit
{
  echo "# Docker's own disk (limit-docker-disk.sh)"
  echo "$IMG $MNT ext4 loop,noatime 0 2"
  for d in "${DIRS[@]}"; do
    echo "$MNT/$d /var/lib/$d none bind,x-systemd.requires-mounts-for=$MNT 0 0"
  done
} >> /etc/fstab
mount "$MNT"
for d in "${DIRS[@]}"; do
  mkdir -p "$MNT/$d"
  if [ -d "/var/lib/$d" ]; then
    say "Copying /var/lib/$d"
    cp -a "/var/lib/$d/." "$MNT/$d/"
    mv "/var/lib/$d" "/var/lib/$d.before-limit"
  fi
  mkdir -p "/var/lib/$d"
  mount "/var/lib/$d"
done
# Without the disk, Docker must not start: it would fill the boot disk with a second copy.
for s in docker containerd; do
  mkdir -p "/etc/systemd/system/$s.service.d"
  printf '[Unit]\nRequiresMountsFor=/var/lib/docker /var/lib/containerd\n' > "/etc/systemd/system/$s.service.d/limit-disk.conf"
done
systemctl daemon-reload
systemctl start containerd docker
trap - ERR
say "Done. Docker now has $SIZE GB:"
df -h /var/lib/docker
say "Restart the machine once and check that Docker is up. Then delete the old copies:"
say "  sudo rm -rf /var/lib/docker.before-limit /var/lib/containerd.before-limit /etc/fstab.before-limit"
