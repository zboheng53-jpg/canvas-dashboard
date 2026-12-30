from pathlib import Path


def test_zhihuishu_login_cleanup_timer_uses_cleanup_cli():
    repo_root = Path(__file__).parents[1]
    service = repo_root / "deploy" / "zhihuishu-login-cleanup.service"
    timer = repo_root / "deploy" / "zhihuishu-login-cleanup.timer"

    service_text = service.read_text(encoding="utf-8")
    timer_text = timer.read_text(encoding="utf-8")

    assert "WorkingDirectory=/home/ubuntu/canvas-dashboard" in service_text
    assert ".venv/bin/python zhihuishu_login_sessions.py --cleanup-expired" in service_text
    assert ".venv/bin/python tongji_login_sessions.py --cleanup-expired" in service_text
    assert "OnBootSec=" in timer_text
    assert "OnUnitActiveSec=" in timer_text


def test_nginx_overwrites_forwarded_for_with_the_connecting_client_ip():
    repo_root = Path(__file__).parents[1]
    nginx = (repo_root / "deploy" / "canvas-dashboard.nginx").read_text(encoding="utf-8")

    assert "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;" not in nginx
    assert nginx.count("proxy_set_header X-Forwarded-For $remote_addr;") >= 3


def test_backup_service_and_timer_run_encrypted_backup_cli():
    repo_root = Path(__file__).parents[1]
    service = (repo_root / "deploy" / "canvas-dashboard-backup.service").read_text(encoding="utf-8")
    timer = (repo_root / "deploy" / "canvas-dashboard-backup.timer").read_text(encoding="utf-8")
    runner = (repo_root / "deploy" / "run-backup.sh").read_text(encoding="utf-8")

    assert "run-backup.sh" in service
    assert "scripts/backup_data.py" in runner and "create" in runner
    assert "--public-key /etc/canvas-dashboard/backup-public.pem" in runner
    assert "seq 1 20" in runner
    assert "OnCalendar=daily" in timer
    assert "Persistent=true" in timer


def test_services_run_from_the_atomic_current_release():
    repo_root = Path(__file__).parents[1]
    web = (repo_root / "deploy" / "canvas-dashboard.service").read_text(encoding="utf-8")
    worker = (repo_root / "deploy" / "zhihuishu-worker.service").read_text(encoding="utf-8")
    cleanup = (repo_root / "deploy" / "zhihuishu-login-cleanup.service").read_text(encoding="utf-8")

    for text in (web, worker, cleanup):
        assert "WorkingDirectory=/home/ubuntu/canvas-dashboard/current" in text
    assert "EnvironmentFile=-/etc/canvas-dashboard/canvas-dashboard.env" in web


def test_deploy_archive_uses_only_tracked_release_files():
    repo_root = Path(__file__).parents[1]
    deploy_script = (
        repo_root
        / ".agents"
        / "skills"
        / "deploy-canvas-dashboard"
        / "scripts"
        / "deploy.ps1"
    ).read_text(encoding="utf-8")
    attributes = (repo_root / ".gitattributes").read_text(encoding="utf-8")

    assert "git archive" in deploy_script
    assert "-czf $TarFile *" not in deploy_script
    assert ".agents export-ignore" in attributes


def test_deploy_archive_excludes_non_runtime_files():
    repo_root = Path(__file__).parents[1]
    attributes = (repo_root / ".gitattributes").read_text(encoding="utf-8")

    for entry in (
        "AGENTS.md export-ignore",
        "CLAUDE.md export-ignore",
        "README.md export-ignore",
        "docs export-ignore",
        "tests export-ignore",
        "*.bat export-ignore",
        "*.vbs export-ignore",
        "scripts/*.ps1 export-ignore",
        "deploy/*.md export-ignore",
        "deploy/known_hosts export-ignore",
        "drafts export-ignore",
        "tongji-timetable-exporter-v1.2 export-ignore",
        "使用教程.txt export-ignore",

    ):
        assert entry in attributes


def test_release_installer_checks_and_restarts_all_units():
    repo_root = Path(__file__).parents[1]
    install = (repo_root / "deploy" / "install-release.sh").read_text(encoding="utf-8")
    rollback = (repo_root / "deploy" / "rollback-release.sh").read_text(encoding="utf-8")

    assert "nginx -t" in install
    assert "zhihuishu-worker.service" in install
    assert "zhihuishu-login-cleanup.timer" in install
    assert "canvas-dashboard-backup.timer" in install
    assert "curl" in install and "/healthz" in install
    assert "canvas-dashboard.https.nginx" in install
    assert ".previous-release" in install
    assert ".previous-release" in rollback
    assert "canvas-dashboard.https.nginx" in rollback
    assert "seq 1 20" in rollback
    assert "-ignore_readdir_race" in install
    assert '[ ! -e "$path" ] || exit 1' in install
    assert 'ln -sfn "$root/data" "$release/data"' in install
    assert 'python3 -m venv "$release/.venv"' in install
    assert 'ln -sfn "$root/.venv" "$release/.venv"' not in install
    for script in (install, rollback):
        assert "sudo test -f /etc/letsencrypt/live/canvas-dashboard.xyz/fullchain.pem" in script
        assert "--resolve canvas-dashboard.xyz:443:127.0.0.1" in script


def test_release_verification_has_a_single_failure_rollback_and_shared_maintenance_lock():
    repo_root = Path(__file__).parents[1]
    install = (repo_root / "deploy" / "install-release.sh").read_text(encoding="utf-8")
    assert "trap rollback_on_failure EXIT" in install
    assert install.index("trap rollback_on_failure EXIT") < install.index('if ! activate_release "$release"')
    assert install.index('trap - EXIT', install.index('systemctl is-active --quiet canvas-dashboard-backup.timer')) > install.index('https://canvas-dashboard.xyz/healthz')
    for name in ("install-release.sh", "rollback-release.sh", "run-backup.sh"):
        text = (repo_root / "deploy" / name).read_text(encoding="utf-8")
        assert 'exec 9>"$root/.maintenance.lock"' in text
        assert "flock -w 300 9" in text
    for name in ("canvas-dashboard.service", "zhihuishu-worker.service"):
        text = (repo_root / "deploy" / name).read_text(encoding="utf-8")
        assert "EnvironmentFile=-/etc/canvas-dashboard/canvas-dashboard.env" in text
        assert "EnvironmentFile=-/home/ubuntu/canvas-dashboard/current/release.env" in text
        assert "ExecStart=/home/ubuntu/canvas-dashboard/current/.venv/bin/python" in text


def test_release_installer_builds_the_browser_login_image_before_activation():
    repo_root = Path(__file__).parents[1]
    install = (repo_root / "deploy" / "install-release.sh").read_text(encoding="utf-8")
    builder = (repo_root / "deploy" / "build-zhihuishu-login-image.sh").read_text(encoding="utf-8")

    assert "build_browser_login_image" in install
    assert "build-zhihuishu-login-image.sh" in install
    assert 'cd "$source"' in install
    assert "canvas-dashboard-zhihuishu-login:latest" in builder
    assert install.index('build_browser_login_image "$release"') < install.index('activate_release "$release"')


def test_browser_login_image_proxies_loopback_only_chromium_debugger():
    repo_root = Path(__file__).parents[1]
    builder = (repo_root / "deploy" / "build-zhihuishu-login-image.sh").read_text(encoding="utf-8")
    entrypoint = (repo_root / "deploy" / "zhihuishu-login-browser-entrypoint.sh").read_text(encoding="utf-8")

    assert "socat" in builder
    assert "CHROME_REMOTE_DEBUGGING_PROXY_PORT" in entrypoint
    assert "TCP-LISTEN" in entrypoint
    assert "TCP:127.0.0.1" in entrypoint


def test_release_installer_prunes_old_releases_after_health_checks():
    repo_root = Path(__file__).parents[1]
    install = (repo_root / "deploy" / "install-release.sh").read_text(encoding="utf-8")

    assert "release_retention=5" in install
    assert "prune_old_releases" in install
    assert 'readlink -f "$root/current"' in install
    assert 'cat "$root/.previous-release"' in install
    assert 'rm -rf -- "$candidate"' in install
    assert install.index("systemctl is-active --quiet canvas-dashboard-backup.timer") < install.rindex(
        "prune_old_releases"
    )


def test_calendar_token_paths_are_not_written_to_nginx_access_logs():
    repo_root = Path(__file__).parents[1]
    nginx = (repo_root / "deploy" / "canvas-dashboard.nginx").read_text(encoding="utf-8")

    assert "location ^~ /calendar/" in nginx
    calendar_location = nginx.split("location ^~ /calendar/", 1)[1].split("}", 1)[0]
    assert "access_log off;" in calendar_location


def test_https_template_redirects_http_and_protects_calendar_tokens():
    repo_root = Path(__file__).parents[1]
    https_nginx = (repo_root / "deploy" / "canvas-dashboard.https.nginx").read_text(encoding="utf-8")

    assert "listen 443 ssl" in https_nginx
    assert "server_name canvas-dashboard.xyz www.canvas-dashboard.xyz;" in https_nginx
    assert "return 301 https://canvas-dashboard.xyz$request_uri;" in https_nginx
    assert "/etc/letsencrypt/live/canvas-dashboard.xyz/fullchain.pem" in https_nginx
    calendar_location = https_nginx.split("location ^~ /calendar/", 1)[1].split("}", 1)[0]
    assert "access_log off;" in calendar_location


def test_nginx_protects_tongji_vnc_by_the_current_user_session():
    repo_root = Path(__file__).parents[1]
    for name in ("canvas-dashboard.nginx", "canvas-dashboard.https.nginx"):
        nginx = (repo_root / "deploy" / name).read_text(encoding="utf-8")
        assert "/api/schedule/login-session-auth" in nginx
        assert "^/tji-vnc/(?<tji_port>62[0-9]{2})" in nginx
        assert "@tongji_vnc_denied" in nginx


def test_nginx_drops_untrusted_forwarded_host_and_prefix_and_hides_vnc_tokens():
    repo_root = Path(__file__).parents[1]
    for name in ("canvas-dashboard.nginx", "canvas-dashboard.https.nginx"):
        nginx = (repo_root / "deploy" / name).read_text(encoding="utf-8")
        dashboard = nginx.rsplit("location / {", 1)[1].split("}", 1)[0]
        assert 'proxy_set_header X-Forwarded-Host "";' in dashboard
        assert 'proxy_set_header X-Forwarded-Prefix "";' in dashboard
        assert "vnc-denied.log combined" not in nginx
        assert nginx.count("error_log /dev/null;") == 8
        assert nginx.count("access_log off;") == 9


def test_https_enable_script_gates_dns_certificate_and_secure_cookie():
    repo_root = Path(__file__).parents[1]
    script = (repo_root / "deploy" / "enable-https.sh").read_text(encoding="utf-8")

    assert "124.222.188.101" in script
    assert "certbot certonly" in script
    assert "CANVAS_DASHBOARD_COOKIE_SECURE=1" in script
    assert "CANVAS_DASHBOARD_ICP_NUMBER=闽ICP备2026026558号-1" in script
    assert "CANVAS_DASHBOARD_APPLE_CALENDAR_ENABLED=1" in script
    assert "canvas-dashboard.https.nginx" in script
    assert "nginx -t" in script
    assert "--resolve \"$domain:443:127.0.0.1\"" in script
    assert "--resolve \"$domain:80:127.0.0.1\"" in script


def test_gunicorn_runs_one_agent_scheduler_per_serving_process(monkeypatch):
    from threading import Event
    from types import SimpleNamespace
    from unittest.mock import Mock

    import agent_refresh
    from deploy import gunicorn_conf

    start = Mock(side_effect=Event)
    monkeypatch.setattr(agent_refresh, "start", start)
    worker = SimpleNamespace(cfg=SimpleNamespace(workers=1), log=Mock())
    gunicorn_conf.post_worker_init(worker)
    gunicorn_conf.post_worker_init(worker)
    start.assert_called_once_with()
    assert not worker.agent_refresh_stop.is_set()
    gunicorn_conf.worker_exit(None, worker)
    assert worker.agent_refresh_stop.is_set()

    other = SimpleNamespace(cfg=SimpleNamespace(workers=2), log=Mock())
    gunicorn_conf.post_worker_init(other)
    gunicorn_conf.worker_exit(None, other)
    start.assert_called_once_with()
    other.log.error.assert_called_once()


def test_phase4_gunicorn_and_sync_worker_systemd_units():
    repo_root = Path(__file__).parents[1]
    web = (repo_root / "deploy" / "canvas-dashboard.service").read_text(encoding="utf-8")
    sync_worker = (repo_root / "deploy" / "canvas-sync-worker.service").read_text(encoding="utf-8")
    reqs = (repo_root / "requirements.txt").read_text(encoding="utf-8")

    # Safe single-worker default (1 worker x 16 gthreads) configurable via env vars;
    # Environment= defaults must precede EnvironmentFile= so /etc/canvas-dashboard/canvas-dashboard.env can override.
    assert "-m gunicorn" in web
    assert "--config deploy/gunicorn_conf.py" in web
    assert "Environment=CANVAS_DASHBOARD_WEB_WORKERS=1" in web
    assert "Environment=CANVAS_DASHBOARD_WEB_THREADS=16" in web
    assert web.index("Environment=CANVAS_DASHBOARD_WEB_WORKERS=1") < web.index(
        "EnvironmentFile=-/etc/canvas-dashboard/canvas-dashboard.env"
    )
    assert web.index("Environment=CANVAS_DASHBOARD_WEB_THREADS=16") < web.index(
        "EnvironmentFile=-/etc/canvas-dashboard/canvas-dashboard.env"
    )
    assert "--workers ${CANVAS_DASHBOARD_WEB_WORKERS}" in web
    assert "--threads ${CANVAS_DASHBOARD_WEB_THREADS}" in web
    assert "--workers 2" not in web
    # Systemd ExecStart does not support POSIX ':-' default expansion syntax.
    assert ":-" not in web
    assert "--worker-class gthread" in web
    assert "app:app" in web
    # Comment documents SQLite migration prerequisite for enabling multi-worker mode
    assert "_tasks" in web and "_pending_iam_sessions" in web and "SQLite" in web

    # Standalone async sync worker aligned with main service security, graceful SIGTERM & logging
    assert "WorkingDirectory=/home/ubuntu/canvas-dashboard/current" in sync_worker
    assert "Environment=CANVAS_SYNC_WORKER_POLL_INTERVAL=2.0" in sync_worker
    assert sync_worker.index("Environment=CANVAS_SYNC_WORKER_POLL_INTERVAL=2.0") < sync_worker.index(
        "EnvironmentFile=-/etc/canvas-dashboard/canvas-dashboard.env"
    )
    assert "EnvironmentFile=-/etc/canvas-dashboard/canvas-dashboard.env" in sync_worker
    assert "EnvironmentFile=-/home/ubuntu/canvas-dashboard/current/release.env" in sync_worker
    assert (
        "ExecStart=/home/ubuntu/canvas-dashboard/current/.venv/bin/python sync_worker.py "
        "--poll-interval ${CANVAS_SYNC_WORKER_POLL_INTERVAL}"
    ) in sync_worker
    assert "KillSignal=SIGTERM" in sync_worker
    assert "TimeoutStopSec=30" in sync_worker
    assert "SyslogIdentifier=canvas-sync-worker" in sync_worker
    for hardening in (
        "UMask=0077",
        "PrivateTmp=true",
        "ProtectKernelTunables=true",
        "ProtectKernelModules=true",
        "ProtectControlGroups=true",
        "RestrictSUIDSGID=true",
        "LockPersonality=true",
        "NoNewPrivileges=true",
    ):
        assert hardening in web
        assert hardening in sync_worker

    assert "gunicorn" in reqs
    assert "httpx" in reqs


def test_phase4_install_and_rollback_manage_sync_worker_controllably():
    repo_root = Path(__file__).parents[1]
    install = (repo_root / "deploy" / "install-release.sh").read_text(encoding="utf-8")
    rollback = (repo_root / "deploy" / "rollback-release.sh").read_text(encoding="utf-8")

    for script in (install, rollback):
        assert "canvas-sync-worker.service" in script
        assert "CANVAS_SYNC_WORKER_ENABLED" in script
        assert "systemctl enable canvas-sync-worker.service" in script
        assert "systemctl restart canvas-sync-worker.service" in script
        assert "systemctl disable --now canvas-sync-worker.service" in script
    assert "systemctl is-active --quiet canvas-sync-worker.service" in install


def test_phase4_run_backup_uses_sqlite_online_hot_backup_when_app_db_exists():
    repo_root = Path(__file__).parents[1]
    runner = (repo_root / "deploy" / "run-backup.sh").read_text(encoding="utf-8")

    assert '[ -f "$root/data/app.db" ]' in runner
    assert "sqlite3" in runner
    assert ".backup(" in runner
    # Hot backup path must not stop services before staging; legacy else branch still stops services.
    hot_branch = runner.split('[ -f "$root/data/app.db" ]', 1)[1].split("\nelse\n", 1)[0]
    legacy_branch = runner.split("\nelse\n", 1)[1]
    assert "systemctl stop" not in hot_branch
    assert "systemctl stop canvas-dashboard.service zhihuishu-worker.service" in legacy_branch
    assert "--data-dir \"$staging_dir\"" in hot_branch
    assert "create-recovery-guard" in runner
