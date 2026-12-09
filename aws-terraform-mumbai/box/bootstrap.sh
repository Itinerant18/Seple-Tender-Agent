#!/bin/bash
# First-boot setup for the SEPLE box. Safe to re-run.
set -euxo pipefail
cd /opt/seple
source box.env

# --- swap: the box is 4 GB; swap absorbs spikes instead of the OOM killer.
if [ ! -f /swapfile ]; then
  dd if=/dev/zero of=/swapfile bs=1M count=2048
  chmod 600 /swapfile
  mkswap /swapfile
  echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi
swapon -a

# --- docker + pinned compose plugin (checksum verified).
dnf install -y docker iptables-nft
COMPOSE_VERSION=v5.8.1
COMPOSE_SHA256=cf2713394ca63900da5d00e0be12045634cea93a504e1ab2f2ae24eed7f2d359
mkdir -p /usr/local/lib/docker/cli-plugins
if ! echo "$COMPOSE_SHA256  /usr/local/lib/docker/cli-plugins/docker-compose" | sha256sum -c --status 2>/dev/null; then
  curl -fsSL -o /tmp/docker-compose \
    "https://github.com/docker/compose/releases/download/${COMPOSE_VERSION}/docker-compose-linux-x86_64"
  echo "$COMPOSE_SHA256  /tmp/docker-compose" | sha256sum -c
  install -m 0755 /tmp/docker-compose /usr/local/lib/docker/cli-plugins/docker-compose
fi
mkdir -p /etc/docker
cat > /etc/docker/daemon.json <<'EOF'
{ "log-driver": "json-file", "log-opts": { "max-size": "10m", "max-file": "3" } }
EOF

# --- data volume (Postgres, agent data, Caddy certs). Attached after boot, so wait.
ROOT_DISK=$(lsblk -no PKNAME "$(findmnt -no SOURCE /)")
DATA_DEV=""
for _ in $(seq 1 60); do
  DATA_DEV=$(lsblk -dno NAME,TYPE | awk -v r="$ROOT_DISK" '$2=="disk" && $1!=r {print "/dev/"$1; exit}')
  [ -n "$DATA_DEV" ] && break
  sleep 5
done
[ -n "$DATA_DEV" ] || { echo "data volume never attached" >&2; exit 1; }
# Format only a blank disk. Never touch one that already has a filesystem.
if ! blkid "$DATA_DEV" >/dev/null 2>&1; then
  mkfs.xfs -L sepledata "$DATA_DEV"
fi
mkdir -p /data
grep -q 'LABEL=sepledata' /etc/fstab || echo 'LABEL=sepledata /data xfs defaults,nofail 0 2' >> /etc/fstab
mountpoint -q /data || mount /data
mkdir -p /data/postgres /data/hermes /data/caddy

systemctl enable --now docker

# --- NAT for the private subnet (re-applied after docker on every boot).
cat > /etc/systemd/system/seple-nat.service <<'EOF'
[Unit]
Description=SEPLE NAT rules for the private subnet
After=docker.service network-online.target
Requires=docker.service
PartOf=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/bash /opt/seple/nat.sh

[Install]
WantedBy=multi-user.target
EOF

# --- nightly backup to S3, 02:00 IST.
cat > /etc/systemd/system/seple-backup.service <<'EOF'
[Unit]
Description=SEPLE nightly backup (Postgres dump + agent data) to S3
After=docker.service

[Service]
Type=oneshot
ExecStart=/bin/bash /opt/seple/backup.sh
EOF
cat > /etc/systemd/system/seple-backup.timer <<'EOF'
[Unit]
Description=SEPLE nightly backup

[Timer]
OnCalendar=*-*-* 20:30:00 UTC
Persistent=true

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable --now seple-nat.service seple-backup.timer

# --- first deploy. Images may not be in ECR yet on the very first boot.
bash /opt/seple/deploy.sh || echo "first deploy failed (images not pushed yet?) - rerun /opt/seple/deploy.sh"
