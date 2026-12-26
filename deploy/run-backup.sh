#!/usr/bin/env bash
set -euo pipefail

root=/home/ubuntu/canvas-dashboard
touch "$root/.maintenance.lock"
chown ubuntu:ubuntu "$root/.maintenance.lock"
exec 9>"$root/.maintenance.lock"
flock -w 300 9
backup_tool="$root/current/scripts/backup_data.py"
if [ -f "$root/incoming/backup_data.py" ]; then
    backup_tool="$root/incoming/backup_data.py"
elif [ ! -f "$backup_tool" ]; then
    backup_tool="$root/incoming/backup_data.py"
fi
stopped=0
staging_dir=""

finish() {
    status=$?
    trap - EXIT
    if [ -n "$staging_dir" ] && [ -d "$staging_dir" ]; then
        rm -rf -- "$staging_dir" || true
    fi
    if [ "$stopped" -eq 1 ]; then
        systemctl start canvas-dashboard.service zhihuishu-worker.service || status=1
        healthy=0
        for attempt in $(seq 1 20); do
            if curl -fsS --max-time 5 http://127.0.0.1:5000/healthz >/dev/null 2>&1; then
                healthy=1
                break
            fi
            sleep 1
        done
        if [ "$healthy" -ne 1 ]; then
            echo "Services did not become healthy after backup" >&2
            status=1
        fi
    fi
    exit "$status"
}
trap finish EXIT

install -d -o ubuntu -g ubuntu -m 0700 "$root/backups"
backup_python="$root/current/.venv/bin/python"
if [ ! -x "$backup_python" ]; then
    backup_python="$root/.venv/bin/python"
fi

if [ -f "$root/data/app.db" ]; then
    # Online hot backup for SQLite WAL via sqlite3.Connection.backup() (zero downtime).
    staging_dir="$(mktemp -d "$root/backups/.hot-backup-XXXXXX")"
    chown ubuntu:ubuntu "$staging_dir"
    chmod 0700 "$staging_dir"
    runuser -u ubuntu -- "$backup_python" - "$root/data" "$staging_dir" <<'PY'
import shutil
import sqlite3
import sys
from pathlib import Path, PurePosixPath

src_root = Path(sys.argv[1]).resolve()
dst_root = Path(sys.argv[2]).resolve()

EXCLUDED_DIRS = {
    "zhihuishu_chromium_profile",
    ".quarantine",
    ".account_locks",
    ".profile_locks",
    "tongji_login_profile",
}
EXCLUDED_FILES = {
    "app.db",
    "app.db-wal",
    "app.db-shm",
    "holiday_cache.json",
    "term_cache.json",
    "zhihuishu_status.json",
    "zhihuishu_login_session.json",
    "tongji_login_session.json",
    "zhihuishu_worker.lock",
    ".account_deletion_ledger.json",
    ".worker_browser_lease.json",
    ".browser_capacity.lock",
    "agent_token_index.json",
    "worker_heartbeat.json",
}

src_db = src_root / "app.db"
dst_db = dst_root / "app.db"
src_conn = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True, timeout=30.0)
try:
    dst_conn = sqlite3.connect(str(dst_db))
    try:
        with dst_conn:
            src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
finally:
    src_conn.close()

for path in src_root.rglob("*"):
    rel = PurePosixPath(path.relative_to(src_root).as_posix())
    if any(part in EXCLUDED_DIRS for part in rel.parts):
        continue
    if path.is_symlink() or not path.is_file():
        continue
    name = rel.name
    if (
        name in EXCLUDED_FILES
        or name.endswith("_cache.json")
        or name.startswith("server.log")
        or ".corrupt-" in name
    ):
        continue
    target = dst_root.joinpath(*rel.parts)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(path, target)
PY
    runuser -u ubuntu -- "$backup_python" \
        "$backup_tool" create \
        --data-dir "$staging_dir" \
        --output-dir "$root/backups" \
        --public-key /etc/canvas-dashboard/backup-public.pem \
        --retention 7
else
    systemctl stop canvas-dashboard.service zhihuishu-worker.service
    stopped=1
    runuser -u ubuntu -- "$backup_python" \
        "$backup_tool" create \
        --data-dir "$root/data" \
        --output-dir "$root/backups" \
        --public-key /etc/canvas-dashboard/backup-public.pem \
        --retention 7
fi

runuser -u ubuntu -- "$backup_python" \
    "$backup_tool" create-recovery-guard \
    --data-dir "$root/data" \
    --output-dir "$root/backups/recovery-guards" \
    --public-key /etc/canvas-dashboard/backup-public.pem \
    --retention 7
