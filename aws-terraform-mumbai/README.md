# SEPLE tender platform — Mumbai (ap-south-1)

Single EC2 box + scheduled Fargate scanner. Replaces `../aws-terraform` (Singapore).

```
Internet ─► EIP ─► EC2 t3a.medium (own VPC 10.20.0.0/16, box IP 10.20.0.10)
                    ├─ caddy        auto-TLS for API_HOSTS / AGENT_HOSTS
                    ├─ tender-api   :8000
                    ├─ hermes       agent dashboard :9119
                    ├─ db           Postgres 16, data on /data (separate EBS)
                    └─ NAT for the private subnet (same egress IP)
EventBridge 00:30 UTC ─► Fargate scanner + SearXNG (private subnet, EFS sessions)
```

## Layout
- `*.tf` — infrastructure. Local state in this folder (gitignored); back it up after every apply.
- `box/` — uploaded to `s3://<ops bucket>/box/` by Terraform; the box syncs it on every deploy.
  - `bootstrap.sh` first boot (docker, data volume, swap, NAT, backup timer)
  - `deploy.sh` sync config, render env, pull, restart (CI runs this over SSM)
  - `render-env.py` per-service env files from Secrets Manager (explicit allowlists)
  - `backup.sh` nightly pg_dump + agent data → `s3://<ops bucket>/backups/` (30 days)
  - `restore.sh <ts>` restore a migration dump into an **empty** DB
  - `nat.sh` NAT rules that coexist with Docker (never flushes the ruleset)

## Operate
```bash
# Shell on the box (no SSH, no open port):
aws ssm start-session --region ap-south-1 --target <box_instance_id>

# Deploy now (same as CI):
sudo bash /opt/seple/deploy.sh
# Change box config (box/*, hosts): edit, then `terraform apply`, then deploy.

# Logs
cd /opt/seple && sudo docker compose --env-file box.env logs -f --tail 100 tender-api
```

## Safety rails
- The instance ignores AMI/user_data drift and has termination protection: Terraform never replaces it.
- `/data` (Postgres, agent data, Caddy certs) is a separate encrypted EBS volume with `prevent_destroy`, snapshotted weekly (DLM, 4 kept).
- Secrets never pass through Terraform: the secret container is managed here, its value via CLI.
- Scanner schedule is `scanner_schedule_enabled` (default false). Only one scanner — Singapore or Mumbai — may be enabled at a time.
- `TENDER247_MODE=email_only` until a Tender247 login from this IP is deliberately tested.
