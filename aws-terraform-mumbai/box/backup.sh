#!/bin/bash
# Nightly: Postgres custom-format dump + agent data tarball -> S3 (30-day expiry).
set -euo pipefail
cd /opt/seple
source box.env
d=$(date -u +%F)
docker compose --env-file box.env -f docker-compose.yml exec -T db \
  pg_dump -U postgres -Fc tenders \
  | aws s3 cp - "s3://${OPS_BUCKET}/backups/db/tenders-${d}.dump" --region "$AWS_REGION" --only-show-errors
# The agent keeps writing while we read; GNU tar exits 1 for "file changed as
# we read it" but the archive is still valid. Only exit >=2 is a real failure.
{ tar -C /data --warning=no-file-changed -czf - hermes || [ $? -eq 1 ]; } \
  | aws s3 cp - "s3://${OPS_BUCKET}/backups/hermes/hermes-${d}.tgz" --region "$AWS_REGION" --only-show-errors
echo "backup ${d} done"
