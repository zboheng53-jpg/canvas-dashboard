#!/usr/bin/env bash
set -euo pipefail

root=/home/ubuntu/canvas-dashboard
archive=${1:?archive path is required}
release_name=${2:?release name is required}
releases="$root/releases"
release="$releases/$release_name"
release_retention=5

# Serialize release activation and backups without touching the data tree.
sudo touch "$root/.maintenance.lock"
sudo chown ubuntu:ubuntu "$root/.maintenance.lock"
exec 9>"$root/.maintenance.lock"
flock -w 300 9

case "$release_name" in
    *[!A-Za-z0-9._-]*|"") echo "Invalid release name" >&2; exit 2 ;;
esac
case "$archive" in
    "$root"/incoming/*.tar.gz) ;;
    *) echo "Archive must be under $root/incoming" >&2; exit 2 ;;
esac

install_configs() {
    local source=$1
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
        if [ -f "$source/deploy/$unit" ]; then
            sudo install -m 0644 "$source/deploy/$unit" "/etc/systemd/system/$unit" || return
        fi
    done
    local nginx_source="$source/deploy/canvas-dashboard.nginx"
    if sudo test -f /etc/letsencrypt/live/canvas-dashboard.xyz/fullchain.pem &&
       [ -f "$source/deploy/canvas-dashboard.https.nginx" ]; then
        nginx_source="$source/deploy/canvas-dashboard.https.nginx"
    fi
    sudo install -m 0644 "$nginx_source" /etc/nginx/sites-enabled/canvas-dashboard || return
    sudo systemctl daemon-reload || return
    sudo nginx -t || return
}

build_browser_login_image() {
    local source=$1
    (
        cd "$source" || exit 1
        sudo bash deploy/build-zhihuishu-login-image.sh
    ) || return
}

build_oj_vpn_image() {
    local source=$1
    if [ -f "$source/deploy/build-oj-vpn-image.sh" ]; then
        sudo bash "$source/deploy/build-oj-vpn-image.sh" || return
    fi
}

correct_runtime_permissions() {
    # The application and worker run as ubuntu.  Keep all durable user data
    # private. Chromium can remove cache entries while shutting down, so accept
    # only paths that disappeared between discovery and the permission change.
    sudo install -d -o ubuntu -g ubuntu -m 0700 "$root/data" || return
    sudo find "$root/data" -ignore_readdir_race -exec sh -c '
        owner=$1; shift
        for path do
            chown "$owner" "$path" 2>/dev/null || [ ! -e "$path" ] || exit 1
        done
    ' sh ubuntu:ubuntu {} + || return
    sudo find "$root/data" -ignore_readdir_race -type d -exec sh -c '
        for path do
            chmod 0700 "$path" 2>/dev/null || [ ! -e "$path" ] || exit 1
        done
    ' sh {} + || return
    sudo find "$root/data" -ignore_readdir_race -type f -exec sh -c '
        for path do
            chmod 0600 "$path" 2>/dev/null || [ ! -e "$path" ] || exit 1
        done
    ' sh {} + || return
}

sync_worker_enabled() {
    local target=$1
    if [ ! -f "$target/deploy/canvas-sync-worker.service" ] || [ ! -f "$target/sync_worker.py" ]; then
        return 1
    fi
    local flag="${CANVAS_SYNC_WORKER_ENABLED:-}"
    if [ -z "$flag" ] && sudo test -f /etc/canvas-dashboard/canvas-dashboard.env; then
        flag=$(sudo awk -F= '/^[[:space:]]*CANVAS_SYNC_WORKER_ENABLED=/{val=$2} END{gsub(/["'\''[:space:]]/, "", val); print val}' /etc/canvas-dashboard/canvas-dashboard.env 2>/dev/null || true)
    fi
    case "${flag:-1}" in
        0|false|FALSE|no|NO|off|OFF) return 1 ;;
        *) return 0 ;;
    esac
}

activate_release() {
    local target=$1
    ln -sfn "$target" "$root/current.next" || return
    mv -Tf "$root/current.next" "$root/current" || return
    install_configs "$target" || return
    correct_runtime_permissions || return
    sudo systemctl enable canvas-dashboard.service zhihuishu-worker.service || return
    if sudo test -f /etc/canvas-dashboard/oj-vpn.cred && [ -f "$target/deploy/canvas-dashboard-oj-vpn.service" ]; then
        sudo systemctl enable canvas-dashboard-oj-vpn.service || return
        sudo systemctl restart canvas-dashboard-oj-vpn.service || return
    elif [ ! -f "$target/deploy/canvas-dashboard-oj-vpn.service" ]; then
        sudo systemctl disable --now canvas-dashboard-oj-vpn.service 2>/dev/null || true
    fi
    sudo systemctl enable --now zhihuishu-login-cleanup.timer canvas-dashboard-account-cleanup.timer canvas-dashboard-backup.timer || return
    if [ -f "$target/scripts/monitor_runtime.py" ]; then
        sudo systemctl enable --now canvas-dashboard-monitor.timer || return
    else
        # Older rollback releases do not contain the new monitoring entry point.
        sudo systemctl disable --now canvas-dashboard-monitor.timer 2>/dev/null || true
    fi
    sudo systemctl restart canvas-dashboard.service zhihuishu-worker.service || return
    if sync_worker_enabled "$target"; then
        sudo systemctl enable canvas-sync-worker.service || return
        sudo systemctl restart canvas-sync-worker.service || return
    else
        sudo systemctl disable --now canvas-sync-worker.service 2>/dev/null || true
    fi
    sudo systemctl reload nginx || return
}

prune_old_releases() {
    local active rollback name candidate resolved
    local seen=0
    local removed=0

    active=$(readlink -f "$root/current") || return
    rollback=$(cat "$root/.previous-release") || return

    while IFS= read -r name; do
        case "$name" in
            release-*|legacy-*) ;;
            *) continue ;;
        esac

        candidate="$releases/$name"
        resolved=$(readlink -f "$candidate") || return
        case "$resolved" in
            "$releases"/*) ;;
            *) echo "Refusing unsafe release cleanup target: $resolved" >&2; return 1 ;;
        esac

        seen=$((seen + 1))
        if [ "$seen" -le "$release_retention" ] ||
           [ "$resolved" = "$active" ] ||
           [ "$resolved" = "$rollback" ]; then
            continue
        fi

        rm -rf -- "$candidate"
        removed=$((removed + 1))
    done < <(find "$releases" -mindepth 1 -maxdepth 1 -type d -printf '%f\n' | sort -r)

    echo "Pruned $removed old release(s); retained the newest $release_retention plus active rollback targets"
}

mkdir -p "$releases" "$root/incoming"
if [ ! -d "$release" ]; then
    mkdir "$release"
    tar -xzf "$archive" -C "$release"
fi
test -f "$release/app.py"
test -f "$release/deploy/canvas-dashboard.nginx"
test -f "$release/deploy/canvas-dashboard.service"
test -f /etc/canvas-dashboard/backup-public.pem
ln -sfn "$root/data" "$release/data"
if [ -L "$release/.venv" ]; then
    # A retry of a release prepared by an older installer may have a shared
    # environment link. Remove the link only; never mutate its target.
    rm -- "$release/.venv"
fi
if [ ! -x "$release/.venv/bin/python" ] || [ ! -f "$release/dependencies.txt" ]; then
    python3 -m venv "$release/.venv"
    "$release/.venv/bin/python" -m pip install -r "$release/requirements.txt"
    "$release/.venv/bin/python" -m pip freeze > "$release/dependencies.txt"
fi
"$release/.venv/bin/python" "$release/scripts/build_assets.py"
# Only public assets are readable by nginx; runtime data retains 0700/0600.
sudo chmod o+x /home/ubuntu "$root" "$releases" "$release" "$release/frontend"
sudo find "$release/frontend/assets" -type d -exec chmod 0755 {} +
sudo find "$release/frontend/assets" -type f -exec chmod 0644 {} +
sudo -u www-data test -r "$release/frontend/assets/built/manifest.json"

current=""
if [ -L "$root/current" ]; then
    current=$(readlink -f "$root/current")
    if [ "$current" = "$release" ]; then
        # SSH may lose the response after activation and the deploy runner may
        # retry this idempotent installer. Keep the recorded rollback target
        # instead of replacing it with the release that is already active.
        previous=$(cat "$root/.previous-release")
    else
        previous=$current
    fi
else
    legacy="$releases/legacy-$(date -u +%Y%m%dT%H%M%SZ)"
    mkdir "$legacy"
    tar -C "$root" \
        --exclude='./data' \
        --exclude='./.venv' \
        --exclude='./releases' \
        --exclude='./incoming' \
        --exclude='./backups' \
        --exclude='./current' \
        -cf - . | tar -xf - -C "$legacy"
    mkdir -p "$legacy/deploy" "$legacy/scripts"
    cp "$release/scripts/backup_data.py" "$legacy/scripts/backup_data.py"
    cp "$release/deploy/"*.service "$release/deploy/"*.timer "$release/deploy/run-backup.sh" "$legacy/deploy/"
    cp "$release/deploy/canvas-dashboard.https.nginx" "$legacy/deploy/"
    sudo cp /etc/nginx/sites-enabled/canvas-dashboard "$legacy/deploy/canvas-dashboard.nginx"
    sudo chown ubuntu:ubuntu "$legacy/deploy/canvas-dashboard.nginx"
    ln -sfn "$root/data" "$legacy/data"
    ln -sfn "$root/.venv" "$legacy/.venv"
    previous="$legacy"
fi

case "$previous" in
    "$releases"/*) ;;
    *) echo "Refusing unsafe previous release: $previous" >&2; exit 2 ;;
esac
prior_previous=$(cat "$root/.previous-release" 2>/dev/null || true)
if [ "$current" != "$release" ]; then
    printf '%s\n' "$previous" > "$root/.previous-release"
fi

if ! build_browser_login_image "$release"; then
    echo "Browser login image build failed; release was not activated" >&2
    exit 1
fi

if ! build_oj_vpn_image "$release"; then
    echo "OJ VPN image build failed; release was not activated" >&2
    exit 1
fi

# Pin the built browser by immutable image ID for this release.
browser_image=$(sudo docker image inspect --format '{{.Id}}' canvas-dashboard-zhihuishu-login:latest)
case "$browser_image" in
    sha256:*) ;;
    *) echo "Invalid browser image ID" >&2; exit 1 ;;
esac
printf 'ZHIHUISHU_LOGIN_DOCKER_IMAGE=%s\nTONGJI_LOGIN_DOCKER_IMAGE=%s\n' "$browser_image" "$browser_image" > "$release/release.env"
if [ -f "$release/deploy/build-oj-vpn-image.sh" ]; then
    oj_vpn_image=$(sudo docker image inspect --format '{{.Id}}' canvas-dashboard-oj-vpn:latest)
    case "$oj_vpn_image" in sha256:*) ;; *) echo 'Invalid OJ VPN image ID' >&2; exit 1 ;; esac
    printf 'OJ_VPN_IMAGE=%s\n' "$oj_vpn_image" >> "$release/release.env"
fi

rollback_on_failure() {
    status=$?
    trap - EXIT
    if [ "$status" -ne 0 ]; then
        echo "Release verification failed; restoring $previous" >&2
        if activate_release "$previous"; then
            if [ -n "$prior_previous" ]; then
                printf '%s\n' "$prior_previous" > "$root/.previous-release"
            else
                rm -f "$root/.previous-release"
            fi
        else
            echo "Rollback activation also failed; operator action required" >&2
        fi
    fi
    exit "$status"
}
trap rollback_on_failure EXIT

if ! activate_release "$release"; then
    exit 1
fi

for attempt in $(seq 1 20); do
    if curl -fsS --max-time 5 http://127.0.0.1:5000/healthz >/dev/null 2>&1; then
        break
    fi
    if [ "$attempt" -eq 20 ]; then
        echo "Health check failed" >&2
        exit 1
    fi
    sleep 1
done

if sudo test -f /etc/letsencrypt/live/canvas-dashboard.xyz/fullchain.pem; then
    curl -fsS --max-time 10 \
        --resolve canvas-dashboard.xyz:443:127.0.0.1 \
        https://canvas-dashboard.xyz/healthz >/dev/null
fi

systemctl is-active --quiet canvas-dashboard.service
if sudo test -f /etc/canvas-dashboard/oj-vpn.cred && [ -f "$release/deploy/canvas-dashboard-oj-vpn.service" ]; then
    systemctl is-active --quiet canvas-dashboard-oj-vpn.service
fi
systemctl is-active --quiet zhihuishu-worker.service
if [ -f "$release/deploy/canvas-sync-worker.service" ] && [ -f "$release/sync_worker.py" ]; then
    sync_worker_flag="${CANVAS_SYNC_WORKER_ENABLED:-}"
    if [ -z "$sync_worker_flag" ] && sudo test -f /etc/canvas-dashboard/canvas-dashboard.env; then
        sync_worker_flag=$(sudo awk -F= '/^[[:space:]]*CANVAS_SYNC_WORKER_ENABLED=/{val=$2} END{gsub(/["'\''[:space:]]/, "", val); print val}' /etc/canvas-dashboard/canvas-dashboard.env 2>/dev/null || true)
    fi
    case "${sync_worker_flag:-1}" in
        0|false|FALSE|no|NO|off|OFF) ;;
        *) systemctl is-active --quiet canvas-sync-worker.service ;;
    esac
fi
systemctl is-active --quiet zhihuishu-login-cleanup.timer
systemctl is-active --quiet canvas-dashboard-account-cleanup.timer
systemctl is-active --quiet canvas-dashboard-backup.timer
systemctl is-active --quiet canvas-dashboard-monitor.timer
trap - EXIT
if ! prune_old_releases; then
    echo "Warning: release activation succeeded, but old release cleanup failed" >&2
fi
rm -f "$archive"
echo "Activated release $release_name"
