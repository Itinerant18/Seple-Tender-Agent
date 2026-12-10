#!/bin/bash
# Sync config from S3, render env files, pull images, (re)start the stack.
# Idempotent. Used by bootstrap, CI (via SSM) and humans.
#   SERVICES="tender-api hermes" bash /opt/seple/deploy.sh   # subset
set -euo pipefail
cd /opt/seple
source box.env
aws s3 sync "s3://${OPS_BUCKET}/box/" /opt/seple/ --region "$AWS_REGION" --only-show-errors
source box.env
python3 render-env.py

aws ecr get-login-password --region "$AWS_REGION" \
  | docker login --username AWS --password-stdin "$ECR" >/dev/null

C=(docker compose --env-file box.env -f docker-compose.yml)
# shellcheck disable=SC2086
"${C[@]}" pull ${SERVICES:-}
# shellcheck disable=SC2086
"${C[@]}" up -d --remove-orphans ${SERVICES:-}
# The disk holds ~6 GB images; drop superseded ones so a deploy can't fill it.
docker image prune -af >/dev/null
"${C[@]}" ps --format 'table {{.Service}}\t{{.Status}}'
