#!/usr/bin/env bash
# First-boot setup on the cosmocai staging VM (run by cloud-init as root;
# safe to run again). Mounts the persistent data disk, installs the
# `cosmocai` command and starts the stack.
set -euo pipefail
. /etc/cosmocai/stage.env
APP="$(cd "$(dirname "$0")" && pwd)"

echo "== $(date -u +%FT%TZ) cosmocai bootstrap, source $(git -C "$APP/../../.." rev-parse --short=12 HEAD)"

# Data disk (LUN 0): formatted only when it has no filesystem yet, so a
# re-created VM keeps the database, secrets and certificate.
if ! mountpoint -q /data; then
  disk=""
  for i in $(seq 1 60); do
    for candidate in /dev/disk/azure/data/by-lun/0 /dev/disk/azure/scsi1/lun0; do
      [ -e "$candidate" ] && disk="$(readlink -f "$candidate")" && break 2
    done
    sleep 2
  done
  [ -n "$disk" ] || { echo "data disk (LUN 0) not found"; exit 1; }
  if ! blkid "$disk" >/dev/null 2>&1; then
    mkfs.ext4 -q -L ccdata "$disk"
  fi
  mkdir -p /data
  grep -q 'LABEL=ccdata' /etc/fstab || echo 'LABEL=ccdata /data ext4 defaults,nofail,x-systemd.device-timeout=30 0 2' >> /etc/fstab
  mount /data
fi

systemctl enable --now docker
cat > /usr/local/bin/cosmocai <<EOF
#!/usr/bin/env bash
exec "$APP/cosmocai" "\$@"
EOF
chmod 0755 /usr/local/bin/cosmocai "$APP/cosmocai"

"$APP/cosmocai" up
echo "== $(date -u +%FT%TZ) bootstrap finished"
