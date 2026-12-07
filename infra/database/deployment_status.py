"""Publish non-sensitive team DB status to the local node exporter and optional Discord."""

from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys
from urllib.request import HTTPRedirectHandler, Request, build_opener


METRICS = Path("/var/lib/prometheus/node-exporter")
FAILURES = {"migration_blocked", "migration_failed", "recovery_required"}
NOTIFIABLE = FAILURES | {"migration_success", "recovery_verified"}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def atomic_write(path, content, mode):
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        os.fchmod(stream.fileno(), mode)
        stream.write(content)
    temporary.replace(path)


def publish(root, event, fields):
    state_file = root / "deployment-status.json"
    state = json.loads(state_file.read_text()) if state_file.exists() else {}
    if event == "migration_inventory":
        versions = fields["applied_versions"]
        state.update(version=versions[-1] if versions else fields["baseline"],
                     pending=len(fields["pending_versions"]),
                     last_success=(int(datetime.fromisoformat(fields["last_success"]).timestamp())
                                   if fields["last_success"] else 0))
        if not state["pending"]:
            state.update(failed=0, blocked=0)
    elif event in FAILURES:
        state.update(failed=int(event != "migration_blocked"), blocked=int(event == "migration_blocked"),
                     recovery_required=int(fields.get("recovery_required", False)))
    elif event in {"migration_success", "recovery_verified"}:
        state.update(failed=0, blocked=0, recovery_required=0)
    atomic_write(state_file, json.dumps(state), 0o600)

    if METRICS.is_dir():
        metrics = [f'teamdev_db_schema_info{{version="{state.get("version", "unknown")}"}} 1']
        for key in ("pending", "last_success", "failed", "blocked", "recovery_required"):
            metrics.append(f"teamdev_db_migration_{key} {state.get(key, 0)}")
        atomic_write(METRICS / "teamdev_db_migration.prom", "\n".join(metrics) + "\n", 0o644)

    if event not in NOTIFIABLE:
        return
    credentials = os.getenv("CREDENTIALS_DIRECTORY")
    webhook = Path(credentials) / "discord-teamdev" if credentials else None
    if webhook is None or not webhook.is_file():
        return
    url = webhook.read_text().strip()
    if not re.fullmatch(r"https://discord\.com/api/webhooks/[0-9]+/[A-Za-z0-9_-]+", url):
        raise ValueError("Invalid Discord webhook credential")
    notification = [event, fields.get("commit"), fields.get("error_type"), state.get("pending")]
    if state.get("last_notification") == notification:
        return
    payload = {"content": f"DB01 team development: {event} (version {state.get('version', 'unknown')})",
               "allowed_mentions": {"parse": []}}
    request = Request(url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json",
                      "User-Agent": "teamdev-db-cd"})
    with build_opener(NoRedirect()).open(request, timeout=8):
        pass
    state["last_notification"] = notification
    atomic_write(state_file, json.dumps(state), 0o600)


def safe_publish(root, event, fields):
    try:
        publish(root, event, fields)
    except Exception as error:
        # URL and credential values never enter journal or tracebacks.
        print(json.dumps({"event": "migration_telemetry_failed", "error_type": type(error).__name__}),
              file=sys.stderr, flush=True)
