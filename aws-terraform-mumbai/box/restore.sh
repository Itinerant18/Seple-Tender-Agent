#!/bin/bash
# usage: restore.sh <migration-ts>   — restore DB dump into an EMPTY box Postgres (API must be stopped)
set -euo pipefail
cd /opt/seple; source ./box.env
python3 render-env.py
aws ecr get-login-password --region $AWS_REGION | docker login -u AWS --password-stdin $ECR >/dev/null 2>&1
C="docker compose --env-file box.env -f docker-compose.yml"
$C stop tender-api hermes 2>/dev/null || true
$C up -d db 2>&1 | tail -1
for i in $(seq 1 30); do [ "$(docker inspect -f '{{.State.Health.Status}}' seple-db-1)" = healthy ] && break; sleep 3; done
q() { $C exec -T db psql -U postgres -d tenders -Atc "$1"; }
n=$(q "select count(*) from pg_tables where schemaname='public'")
echo "tables before restore: $n"
[ "$n" = 0 ] || { echo "REFUSING: target DB not empty"; exit 1; }
aws s3 cp "s3://$OPS_BUCKET/migration/$1/tenders.dump" /data/restore.dump --only-show-errors
docker cp /data/restore.dump seple-db-1:/tmp/r.dump
$C exec -T db pg_restore -U postgres -d tenders --no-owner --no-privileges --exit-on-error /tmp/r.dump && echo RESTORE_OK
$C exec -T db rm /tmp/r.dump; rm -f /data/restore.dump
for t in $(q "select tablename from pg_tables where schemaname='public' order by 1"); do echo "COUNT $t $(q "select count(*) from public.\"$t\"")"; done
