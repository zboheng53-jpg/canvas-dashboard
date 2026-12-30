def test_backoff_caps_at_one_hour():
    from zhihuishu_worker import next_delay_seconds

    assert next_delay_seconds(0) == 15 * 60
    assert next_delay_seconds(1) == 30 * 60
    assert next_delay_seconds(2) == 60 * 60
    assert next_delay_seconds(5) == 60 * 60


def test_dry_run_once_updates_status(tmp_path, monkeypatch):
    import zhihuishu_store
    from zhihuishu_worker import main

    monkeypatch.setattr(zhihuishu_store, "DATA_DIR", tmp_path)

    assert main(["--once", "--dry-run", "--username", "alice"]) == 0
    status = zhihuishu_store.load_status("alice")
    assert status["worker"] == "dry_run"


def test_scheduled_cycle_skips_fetch_until_interval(tmp_path, monkeypatch):
    import zhihuishu_store
    import zhihuishu_worker

    calls = []

    class FakeBrowser:
        @staticmethod
        def check_session(username):
            calls.append(("check", username))
            return True

        @staticmethod
        def keepalive(username):
            calls.append(("keepalive", username))
            return True

        @staticmethod
        def fetch_assignments(username):
            calls.append(("fetch", username))
            return [{"id": "zhs_1", "title": "作业"}]

    monkeypatch.setattr(zhihuishu_store, "DATA_DIR", tmp_path)
    monkeypatch.setattr(zhihuishu_worker, "zhihuishu_browser", FakeBrowser, raising=False)
    zhihuishu_store.save_status("alice", {"session": "active", "last_fetch_at": 1000.0})

    zhihuishu_worker.run_scheduled_cycle("alice", now=1000.0 + 60)

    assert calls == [("check", "alice"), ("keepalive", "alice")]
    assert zhihuishu_store.load_cache("alice")["items"] == []


def test_scheduled_cycle_fetches_after_interval(isolated_data, monkeypatch):
    import auth
    import zhihuishu_store
    import zhihuishu_worker

    class FakeBrowser:
        @staticmethod
        def check_session(username):
            return True

        @staticmethod
        def keepalive(username):
            return True

        @staticmethod
        def fetch_assignments(username):
            return [{"id": "zhs_1", "title": "作业"}]

    assert auth.register("alice", "password1")[0]
    monkeypatch.setattr(zhihuishu_worker, "zhihuishu_browser", FakeBrowser, raising=False)
    zhihuishu_store.save_status("alice", {"session": "active", "last_fetch_at": 1000.0})

    zhihuishu_worker.run_scheduled_cycle("alice", now=1000.0 + zhihuishu_worker.FETCH_INTERVAL_SECONDS + 1)

    assert zhihuishu_store.load_cache("alice")["items"][0]["id"] == "zhs_1"
    assert (isolated_data / "users" / "alice" / "agent_snapshots.json").exists()


def test_all_users_round_discovers_users_added_after_start(tmp_path, monkeypatch):
    import zhihuishu_store
    import zhihuishu_worker

    monkeypatch.setattr(zhihuishu_store, "DATA_DIR", tmp_path)
    users_dir = tmp_path / "users"
    (users_dir / "alice").mkdir(parents=True)
    calls = []
    runner = lambda username, dry_run=False: calls.append(username) or True

    failures = zhihuishu_worker._run_all_users_round({}, runner=runner)
    (users_dir / "bob").mkdir()
    failures = zhihuishu_worker._run_all_users_round(failures, runner=runner)

    assert calls[0] == "alice"
    assert sorted(calls[1:]) == ["alice", "bob"]
    assert failures == {"alice": 0, "bob": 0}


def test_timed_out_user_does_not_prevent_later_user_cycle(tmp_path, monkeypatch):
    import subprocess

    import zhihuishu_store
    import zhihuishu_worker

    monkeypatch.setattr(zhihuishu_store, "DATA_DIR", tmp_path)
    (tmp_path / "users" / "slow").mkdir(parents=True)
    (tmp_path / "users" / "fast").mkdir()
    calls = []

    class FakeProcess:
        def __init__(self, command, **kwargs):
            self.command = command
            self.username = command[command.index("--username") + 1]
            calls.append(self.username)

        def wait(self, timeout):
            if self.username == "slow":
                raise subprocess.TimeoutExpired(self.command, timeout)
            return 0

    killed = []
    monkeypatch.setattr(zhihuishu_worker.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(zhihuishu_worker, '_kill_process_tree', lambda proc: killed.append(proc.username))
    failures = zhihuishu_worker._run_all_users_round({})

    assert set(calls) == {"fast", "slow"}
    assert len(calls) == 2
    assert failures == {"fast": 0, "slow": 1}
    assert killed == ['slow']
    assert zhihuishu_store.load_status("slow")["worker"] == "error"
    assert "timed out" in zhihuishu_store.load_status("slow")["last_error"]


def test_effective_worker_concurrency_reserves_one_login_slot(monkeypatch):
    import settings
    import zhihuishu_worker

    monkeypatch.setattr(settings, "LOGIN_MAX_SESSIONS", 1)
    monkeypatch.setattr(settings, "ZHIHUISHU_WORKER_MAX_CONCURRENCY", 2)
    assert zhihuishu_worker.effective_worker_concurrency() == 1

    monkeypatch.setattr(settings, "LOGIN_MAX_SESSIONS", 2)
    monkeypatch.setattr(settings, "ZHIHUISHU_WORKER_MAX_CONCURRENCY", 2)
    assert zhihuishu_worker.effective_worker_concurrency() == 1

    monkeypatch.setattr(settings, "LOGIN_MAX_SESSIONS", 3)
    monkeypatch.setattr(settings, "ZHIHUISHU_WORKER_MAX_CONCURRENCY", 2)
    assert zhihuishu_worker.effective_worker_concurrency() == 2

    monkeypatch.setattr(settings, "LOGIN_MAX_SESSIONS", 5)
    monkeypatch.setattr(settings, "ZHIHUISHU_WORKER_MAX_CONCURRENCY", 2)
    assert zhihuishu_worker.effective_worker_concurrency() == 2

    monkeypatch.setattr(settings, "LOGIN_MAX_SESSIONS", 5)
    monkeypatch.setattr(settings, "ZHIHUISHU_WORKER_MAX_CONCURRENCY", 6)
    assert zhihuishu_worker.effective_worker_concurrency() == 4


def test_all_users_round_runs_concurrently_up_to_reserved_cap(tmp_path, monkeypatch):
    import threading
    import time
    import settings
    import zhihuishu_store
    import zhihuishu_worker

    monkeypatch.setattr(zhihuishu_store, "DATA_DIR", tmp_path)
    for name in ("u1", "u2", "u3", "u4"):
        (tmp_path / "users" / name).mkdir(parents=True)

    lock = threading.Lock()
    active = 0
    max_active = 0
    both_entered = threading.Barrier(2)

    def runner(username, dry_run=False):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        try:
            try:
                both_entered.wait(timeout=0.5)
            except threading.BrokenBarrierError:
                time.sleep(0.05)
            return True
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(settings, "LOGIN_MAX_SESSIONS", 3)
    monkeypatch.setattr(settings, "ZHIHUISHU_WORKER_MAX_CONCURRENCY", 2)
    failures = zhihuishu_worker._run_all_users_round({}, runner=runner)
    assert failures == {"u1": 0, "u2": 0, "u3": 0, "u4": 0}
    assert max_active == 2
    assert (tmp_path / "worker_heartbeat.json").exists()

    def runner_serial(u, dry_run=False):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        try:
            time.sleep(0.02)
            return True
        finally:
            with lock:
                active -= 1

    active = 0
    max_active = 0
    monkeypatch.setattr(settings, "LOGIN_MAX_SESSIONS", 2)
    failures = zhihuishu_worker._run_all_users_round({}, runner=runner_serial)
    assert failures == {"u1": 0, "u2": 0, "u3": 0, "u4": 0}
    assert max_active == 1
