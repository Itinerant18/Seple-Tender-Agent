#!/usr/bin/env python3
"""Render per-service env files from Secrets Manager.

Each service gets an explicit allowlist that mirrors its Singapore ECS task
definition, so no container silently gains credentials (e.g. SMTP/Slack keys in
the API would let it start sending alerts). Values never touch stdout.
"""
import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

BOX = Path("/opt/seple")


def load_box_env() -> dict:
    out = {}
    for line in (BOX / "box.env").read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def env_line(key: str, value: str) -> str:
    # Single quotes are literal in compose env_files (no $ interpolation).
    if "'" not in value and "\n" not in value:
        return f"{key}='{value}'"
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "$$").replace("\n", "\\n")
    return f'{key}="{escaped}"'


def write(name: str, values: dict) -> None:
    path = BOX / "env" / name
    path.parent.mkdir(mode=0o700, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text("".join(env_line(k, v) + "\n" for k, v in values.items()))
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def main() -> int:
    box = load_box_env()
    raw = subprocess.run(
        ["aws", "secretsmanager", "get-secret-value", "--secret-id", box["SECRET_ID"],
         "--region", box["AWS_REGION"], "--query", "SecretString", "--output", "text"],
        check=True, capture_output=True, text=True,
    ).stdout
    s = json.loads(raw)

    def pick(keys):
        missing = [k for k in keys if k not in s]
        if missing:
            print(f"secret is missing keys: {missing}", file=sys.stderr)
        return {k: s[k] for k in keys if k in s}

    pw = s["DB_PASSWORD"]
    write("db.env", {"POSTGRES_DB": "tenders", "POSTGRES_USER": "postgres", "POSTGRES_PASSWORD": pw})

    write("api.env", {
        **pick(["OPENAI_API_KEY", "TENDER_INGEST_TOKEN"]),
        "DATABASE_URL": f"postgresql://postgres:{quote(pw, safe='')}@db:5432/tenders",
        "SCAN_SOURCES": "TenderTiger,Tender247,GeM,WebSearch",
    })

    write("hermes.env", {
        **pick([
            "OPENAI_API_KEY",
            "HERMES_DASHBOARD_BASIC_AUTH_USERNAME",
            "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD",
            "HERMES_DASHBOARD_BASIC_AUTH_SECRET",
            "HERMES_DASHBOARD_TENDER_USERNAME",
            "HERMES_DASHBOARD_TENDER_PASSWORD",
            "TEAMS_WEBHOOK_URL",
        ]),
        "TENDER_API_URL": "http://tender-api:8000",
        "HERMES_DASHBOARD": "1",
        "HERMES_DASHBOARD_PORT": "9119",
    })
    print("env files rendered: db.env api.env hermes.env")
    return 0


if __name__ == "__main__":
    sys.exit(main())
