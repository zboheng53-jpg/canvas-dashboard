#!/usr/bin/env bash
set -euo pipefail

root=/home/ubuntu/canvas-dashboard
sudo touch "$root/.maintenance.lock"
sudo chown ubuntu:ubuntu "$root/.maintenance.lock"
exec 9>"$root/.maintenance.lock"
flock -w 300 9
target=${1:-}
if [ -z "$target" ]; then
    target=$(cat "$root/.previous-release")
fi
target=$(readlink -f "$target")
case "$target" in
    "$root"/releases/*) ;;
    *) echo "Refusing unsafe rollback target: $target" >&2; exit 2 ;;
esac
test -f "$target/app.py"

current=$(readlink -f "$root/current")
printf '%s\n' "$current" > "$root/.previous-release"
ln -sfn "$target" "$root/current.next"
mv -Tf "$root/current.next" "$root/current"

for unit in \
    canvas-dashboard.service \
    canvas-sync-worker.service \
    canvas-dashboard-oj-vpn.service \
    zhihuishu-worker.service \
    zhihuishu-login-cleanup.service \
    zhihuishu-login-cleanup.timer \
    canvas-dashboard-account-cleanup.service \
    canvas-dashboard-account-cleanup.timer \
    canvas-dashboard-backup.service \
    canvas-dashboard-backup.timer \
    canvas-dashboard-monitor.service \
    canvas-dashboard-monitor.timer
do
    if [ -f "$target/deploy/$unit" ]; then
        sudo install -m 0644 "$target/deploy/$unit" "/etc/systemd/system/$unit"
    fi
done
nginx_source="$target/deploy/canvas-dashboard.nginx"
if sudo test -f /etc/letsencrypt/live/canvas-dashboard.xyz/fullchain.pem &&
   [ -f "$target/deploy/canvas-dashboard.https.nginx" ]; then
    nginx_source="$target/deploy/canvas-dashboard.https.nginx"
fi
sudo install -m 0644 "$nginx_source" /etc/nginx/sites-enabled/canvas-dashboard
sudo systemctl daemon-reload
if sudo test -f /etc/canvas-dashboard/oj-vpn.cred && [ -f "$target/deploy/canvas-dashboard-oj-vpn.service" ]; then
    sudo systemctl enable canvas-dashboard-oj-vpn.service
    sudo systemctl restart canvas-dashboard-oj-vpn.service
else
    sudo systemctl disable --now canvas-dashboard-oj-vpn.service 2>/dev/null || true
fi
sudo nginx -t
sudo systemctl restart canvas-dashboard.service zhihuishu-worker.service
sync_worker_flag="${CANVAS_SYNC_WORKER_ENABLED:-}"
if [ -z "$sync_worker_flag" ] && sudo test -f /etc/canvas-dashboard/canvas-dashboard.env; then
    sync_worker_flag=$(sudo awk -F= '/^[[:space:]]*CANVAS_SYNC_WORKER_ENABLED=/{val=$2} END{gsub(/["'\''[:space:]]/, "", val); print val}' /etc/canvas-dashboard/canvas-dashboard.env 2>/dev/null || true)
fi
if [ -f "$target/deploy/canvas-sync-worker.service" ] && [ -f "$target/sync_worker.py" ]; then
    case "${sync_worker_flag:-1}" in
        0|false|FALSE|no|NO|off|OFF)
            sudo systemctl disable --now canvas-sync-worker.service 2>/dev/null || true
            ;;
        *)
            sudo systemctl enable canvas-sync-worker.service
            sudo systemctl restart canvas-sync-worker.service
            ;;
    esac
else
    sudo systemctl disable --now canvas-sync-worker.service 2>/dev/null || true
fi
sudo systemctl try-restart zhihuishu-login-cleanup.timer canvas-dashboard-account-cleanup.timer canvas-dashboard-backup.timer
if [ -f "$target/scripts/monitor_runtime.py" ]; then
    sudo systemctl enable --now canvas-dashboard-monitor.timer
else
    sudo systemctl disable --now canvas-dashboard-monitor.timer 2>/dev/null || true
fi
sudo systemctl reload nginx
for attempt in $(seq 1 20); do
    if curl -fsS --max-time 5 http://127.0.0.1:5000/healthz >/dev/null 2>&1; then
        break
    fi
    if [ "$attempt" -eq 20 ]; then
        echo "Rollback health check failed" >&2
        exit 1
    fi
    sleep 1
done
if sudo test -f /etc/letsencrypt/live/canvas-dashboard.xyz/fullchain.pem; then
    curl -fsS --max-time 10 \
        --resolve canvas-dashboard.xyz:443:127.0.0.1 \
        https://canvas-dashboard.xyz/healthz >/dev/null
fi
echo "Rolled back to $(basename "$target")"
