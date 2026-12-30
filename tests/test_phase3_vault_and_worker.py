"""Phase 3 empirical verification: CredentialVault, PlatformAdapter retention,
interactive_lane physical isolation, and >=200-concurrency AsyncSyncWorker.
"""
from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timedelta
import json
import math
import subprocess
import sys
import threading
import time
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
import pytest

try:
    import httpx
except ImportError:
    httpx = None  # type: ignore[assignment]

import app as dashboard_app
import auth
import canvas_auth
from credential_vault import (
    AuthExpiredError,
    CredentialRecord,
    CredentialVault,
    IncompleteSyncError,
    KEY_VERSION_HKDF,
    ReauthRequiredError,
    SchemaAnomalyError,
    UpstreamTransientError,
    V2_PREFIX,
    decrypt_payload,
    derive_platform_fernet_key,
    encrypt_payload,
    get_master_key,
)
import db
import haoke_client
import http_sync
import ketangpai_client
from platforms.adapters import (
    CANONICAL_PLATFORMS,
    CanvasAdapter,
    HaokeAdapter,
    KetangpaiAdapter,
    TongjiOJAdapter,
    ZhihuishuAdapter,
    ZhixuemengAdapter,
    build_default_adapters,
)
from platforms.base import (
    NormalizedPlatformItem,
    PlatformAdapter,
    PlatformCapabilities,
    merge_platform_items_with_retention,
)
import remote_operations
import sync_worker
from sync_worker import (
    AsyncSyncWorker,
    FallbackAsyncHttpClient,
    PRIORITY_AGENT,
    PRIORITY_INTERACTIVE,
    PRIORITY_SILENT,
    enqueue_sync_job,
)
from time_semantics import SHANGHAI_TZ
import tongji_oj_client
import zhihuishu_browser
import zhixuemeng_client


class _FallbackResponse:
    def __init__(self, status_code: int = 200, *, json_data: Any = None, text: str = ""):
        self.status_code = status_code
        self._json_data = json_data
        self.text = text

    def json(self) -> Any:
        return self._json_data


def _build_mock_transport(json_handler, *, force_fallback: bool = False):
    """Return an httpx.MockTransport when httpx is available, or an async fallback transport."""
    if httpx is not None and not force_fallback:
        async def _httpx_handler(request: "httpx.Request") -> "httpx.Response":
            status_code, payload = await json_handler(request.method, str(request.url))
            return httpx.Response(status_code, json=payload)

        return httpx.MockTransport(_httpx_handler)

    async def _fallback_transport(method: str, url: str, **_kwargs: Any) -> _FallbackResponse:
        status_code, payload = await json_handler(method, str(url))
        return _FallbackResponse(status_code, json_data=payload)

    return _fallback_transport


@pytest.fixture(autouse=True)
def _cleanup_db_pools():
    yield
    db.close_all_connections()


def _create_db_user(data_dir, account_id: str, username: str | None = None, *, session_version: int = 1) -> str:
    uname = username or account_id
    with db.transaction(data_dir, immediate=True) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO users
                (account_id, username, password_hash, status, session_version, created_at, extra_json)
            VALUES (?, ?, 'hash', 'active', ?, '2026-01-01T00:00:00Z', '{}')
            """,
            (account_id, uname, session_version),
        )
    return account_id


# ===========================================================================
# 1. CredentialVault: HKDF Isolation, Legacy Compat & Lazy Upgrade
# ===========================================================================

def test_hkdf_account_and_platform_isolation_and_legacy_lazy_upgrade(tmp_path):
    _create_db_user(tmp_path, "acc-alice", "alice")
    _create_db_user(tmp_path, "acc-bob", "bob")

    mkm = get_master_key(tmp_path)
    key_a_hk = derive_platform_fernet_key(mkm, "acc-alice", "haoke")
    key_b_hk = derive_platform_fernet_key(mkm, "acc-bob", "haoke")
    key_a_ktp = derive_platform_fernet_key(mkm, "acc-alice", "ketangpai")
    assert len({key_a_hk, key_b_hk, key_a_ktp}) == 3

    ct_alice = encrypt_payload("acc-alice", "haoke", {"password": "s3cr3t-alice"}, data_dir=tmp_path)
    assert ct_alice.startswith(V2_PREFIX)

    # Same account + platform decrypts cleanly
    plain, is_legacy = decrypt_payload("acc-alice", "haoke", ct_alice, data_dir=tmp_path)
    assert plain == {"password": "s3cr3t-alice"}
    assert is_legacy is False

    # Cross-account or cross-platform decryption MUST fail
    with pytest.raises(InvalidToken):
        decrypt_payload("acc-bob", "haoke", ct_alice, data_dir=tmp_path)
    with pytest.raises(InvalidToken):
        decrypt_payload("acc-alice", "ketangpai", ct_alice, data_dir=tmp_path)

    # Legacy global Fernet ciphertext backward compatibility + lazy upgrade
    legacy_secret_ct = Fernet(mkm).encrypt(json.dumps({"phone": "13800138000", "pwd": "old"}).encode()).decode("ascii")
    legacy_session_ct = Fernet(mkm).encrypt(b"raw-legacy-token").decode("ascii")
    repo = db.PlatformRepo(tmp_path)
    repo.upsert_credentials(
        "acc-alice",
        "zhixuemeng",
        secret_payload_enc=legacy_secret_ct,
        session_payload_enc=legacy_session_ct,
        auto_renew=True,
        key_version=1,
        bump_revision=True,
    )
    repo.upsert_sync_status("acc-alice", "zhixuemeng", {"connection_state": "connected"})
    before_row = repo.get_credentials("acc-alice", "zhixuemeng")
    assert before_row["key_version"] == 1
    assert not before_row["secret_payload_enc"].startswith(V2_PREFIX)
    rev_before = before_row["connection_revision"]

    vault = CredentialVault(tmp_path)
    rec = vault.get("acc-alice", "zhixuemeng", lazy_upgrade=True)
    assert rec.secret_payload == {"phone": "13800138000", "pwd": "old"}
    assert rec.session_payload == {"value": "raw-legacy-token"}
    assert rec.auto_renew is True
    assert rec.key_version == KEY_VERSION_HKDF
    assert rec.connection_revision == rev_before  # lazy upgrade must NOT bump revision
    assert rec.connection_state == "connected"

    # Stored row is now upgraded to HKDF v2 ciphertext
    after_row = repo.get_credentials("acc-alice", "zhixuemeng")
    assert after_row["key_version"] == KEY_VERSION_HKDF
    assert after_row["secret_payload_enc"].startswith(V2_PREFIX)
    assert after_row["session_payload_enc"].startswith(V2_PREFIX)

    # Disconnect bumps revision and clears secrets
    disc = vault.disconnect("acc-alice", "zhixuemeng")
    assert disc.connection_state == "disconnected"
    assert disc.connection_revision == rev_before + 1
    assert disc.secret_payload is None
    assert disc.session_payload is None
    assert disc.auto_renew is False


# ===========================================================================
# 2. run_with_reauth: Transparent Auto-Renew & needs_reauth Transitions
# ===========================================================================

def test_run_with_reauth_auto_renews_once_and_transitions_to_needs_reauth(tmp_path):
    _create_db_user(tmp_path, "acc-1", "u1")
    vault = CredentialVault(tmp_path)

    # Case A: auto_renew=True + secret_payload -> renew once & retry succeeds
    vault.save_credentials(
        "acc-1",
        "ketangpai",
        secret_payload={"account": "stu", "password": "pw"},
        session_payload={"token": "expired-tok"},
        auto_renew=True,
        connection_state="connected",
    )
    attempts = []
    renew_calls = []

    def op(rec: CredentialRecord):
        attempts.append(rec.session_payload["token"])
        if rec.session_payload["token"] == "expired-tok":
            raise AuthExpiredError("token expired")
        return {"items": [1, 2, 3]}

    def renew(secret: dict[str, Any], _rec: CredentialRecord):
        renew_calls.append(secret["account"])
        return {"token": "fresh-tok"}

    res = vault.run_with_reauth("acc-1", "ketangpai", op, renew_fn=renew)
    assert res == {"items": [1, 2, 3]}
    assert attempts == ["expired-tok", "fresh-tok"]
    assert renew_calls == ["stu"]
    updated = vault.get("acc-1", "ketangpai")
    assert updated.session_payload == {"token": "fresh-tok"}
    assert updated.connection_state == "connected"

    # Case B: auto_renew=False -> immediately marks needs_reauth & raises ReauthRequiredError
    vault.save_credentials(
        "acc-1",
        "haoke",
        secret_payload={"account": "stu", "password": "pw"},
        session_payload={"token": "bad-tok"},
        auto_renew=False,
        connection_state="connected",
    )
    with pytest.raises(ReauthRequiredError):
        vault.run_with_reauth(
            "acc-1",
            "haoke",
            lambda _rec: (_ for _ in ()).throw(AuthExpiredError("401")),
            renew_fn=renew,
        )
    hk_rec = vault.get("acc-1", "haoke")
    assert hk_rec.connection_state == "needs_reauth"
    reauth_list = vault.list_reauth_platforms("acc-1")
    assert [p["platform"] for p in reauth_list] == ["haoke"]

    # Case C: UpstreamTransientError & IncompleteSyncError must NOT flip state to needs_reauth
    with pytest.raises(UpstreamTransientError):
        vault.run_with_reauth(
            "acc-1",
            "ketangpai",
            lambda _rec: (_ for _ in ()).throw(UpstreamTransientError("503")),
            renew_fn=renew,
        )
    assert vault.get("acc-1", "ketangpai").connection_state == "connected"

    with pytest.raises(IncompleteSyncError):
        vault.run_with_reauth(
            "acc-1",
            "ketangpai",
            lambda _rec: (_ for _ in ()).throw(IncompleteSyncError("partial")),
            renew_fn=renew,
        )
    assert vault.get("acc-1", "ketangpai").connection_state == "connected"


# ===========================================================================
# 3. 30-Day Unfinished Overdue Retention Merge
# ===========================================================================

def test_merge_platform_items_with_30_day_retention():
    now_sh = datetime(2026, 11, 20, 12, 0, 0, tzinfo=SHANGHAI_TZ)

    existing = [
        # Still present upstream -> kept, retained_after_upstream_drop=False
        NormalizedPlatformItem(
            id="item-present",
            platform="haoke",
            title="HW Active",
            remote_status="pending",
            due_ts="2026-11-25T23:59:00+08:00",
            first_seen_at="2026-11-01T00:00:00Z",
            missing_streak=2,
            retained_after_upstream_drop=True,
        ),
        # Disappeared, unfinished, overdue 10 days (<=30d) -> RETAINED
        NormalizedPlatformItem(
            id="item-retain-10d",
            platform="haoke",
            title="HW Overdue 10d",
            remote_status="pending",
            due_ts="2026-11-10",
            due_date_only=True,
            missing_streak=1,
        ),
        # Disappeared, unfinished, overdue 31 days (>30d) -> PRUNED
        NormalizedPlatformItem(
            id="item-expired-31d",
            platform="haoke",
            title="HW Overdue 31d",
            remote_status="pending",
            due_ts="2026-10-19",
            due_date_only=True,
        ),
        # Disappeared, locally completed -> PRUNED
        NormalizedPlatformItem(
            id="item-local-done",
            platform="haoke",
            title="HW Done Locally",
            remote_status="pending",
            due_ts="2026-11-15",
            due_date_only=True,
        ),
        # Disappeared, locally ignored -> PRUNED
        NormalizedPlatformItem(
            id="item-ignored",
            platform="haoke",
            title="HW Ignored",
            remote_status="pending",
            due_ts="2026-11-15",
            due_date_only=True,
        ),
        # Disappeared, upstream submitted + no local reopen -> PRUNED
        NormalizedPlatformItem(
            id="item-remote-submitted",
            platform="haoke",
            title="HW Submitted Upstream",
            remote_status="submitted",
            due_ts="2026-11-15",
            due_date_only=True,
        ),
        # Disappeared, upstream submitted BUT locally reopened, within 30d -> RETAINED
        NormalizedPlatformItem(
            id="item-reopened",
            platform="haoke",
            title="HW Reopened",
            remote_status="submitted",
            due_ts="2026-11-12",
            due_date_only=True,
        ),
    ]

    incoming = [
        NormalizedPlatformItem(
            id="item-present",
            platform="haoke",
            title="HW Active Updated",
            item_type="测验",
            remote_status="pending",
            due_ts="2026-11-26T00:00:00+08:00",  # midnight -> normalized to prev day 23:59
        ),
        NormalizedPlatformItem(
            id="item-brand-new",
            platform="haoke",
            title="New Notice",
            item_type="通知",
            remote_status="unknown",
            due_ts="2026-11-22",
            due_date_only=True,
        ),
    ]

    local_states = {
        "item-local-done": {"local_completion": "completed", "ignored": False},
        "item-ignored": {"local_completion": "none", "ignored": True},
        "item-reopened": {"local_completion": "reopened", "ignored": False},
    }

    merged = merge_platform_items_with_retention(
        existing,
        incoming,
        local_states,
        now_sh,
        retention_days=30,
    )
    by_id = {it["id"]: it for it in merged}

    assert set(by_id.keys()) == {"item-present", "item-brand-new", "item-retain-10d", "item-reopened"}

    # Present item reset retention flags & preserved first_seen_at & normalized midnight
    assert by_id["item-present"]["retained_after_upstream_drop"] is False
    assert by_id["item-present"]["missing_streak"] == 0
    assert by_id["item-present"]["first_seen_at"] == "2026-11-01T00:00:00Z"
    assert by_id["item-present"]["item_type"] == "quiz"
    assert by_id["item-present"]["due_str"] == "2026-11-25 23:59"

    # Brand new item normalized type & date-only
    assert by_id["item-brand-new"]["item_type"] == "notice"
    assert by_id["item-brand-new"]["due_date_only"] is True
    assert by_id["item-brand-new"]["due_effective_ts"].endswith("23:59:59+08:00")

    # Retained items marked properly
    assert by_id["item-retain-10d"]["retained_after_upstream_drop"] is True
    assert by_id["item-retain-10d"]["missing_streak"] == 2
    assert by_id["item-reopened"]["retained_after_upstream_drop"] is True
    assert by_id["item-reopened"]["missing_streak"] == 1


# ===========================================================================
# 4. Interactive Lane Physical Isolation vs Saturated 6-Thread http_sync Pool
# ===========================================================================

@pytest.mark.perf_budget
def test_interactive_lane_isolated_when_http_sync_saturated(isolated_data, monkeypatch):
    """When all 6 http_sync threads are 100% blocked, interactive login/SMS
    operations must complete with p95 < 50ms and 0 HTTP 429s."""
    monkeypatch.setitem(dashboard_app.app.config, "TESTING", True)
    monkeypatch.setattr(remote_operations, "_tasks", {})

    # Register 6 background users + 20 interactive users
    for i in range(6):
        auth.register(f"bguser{i}", "password123")
    interactive_users = [f"iuser{i}" for i in range(20)]
    for u in interactive_users:
        auth.register(u, "password123")

    # Fast mock for interactive login handler
    monkeypatch.setattr(
        dashboard_app,
        "ktp_password_login",
        lambda username, account, password, remember_password=False: {"ok": True, "user": username},
    )

    all_blocked_started = threading.Barrier(7, timeout=5.0)
    release_bg = threading.Event()
    bg_finished = threading.Barrier(7, timeout=5.0)

    def blocking_sync():
        try:
            all_blocked_started.wait(timeout=5.0)
        except threading.BrokenBarrierError:
            pass
        release_bg.wait(timeout=10.0)
        return {"ok": True}

    try:
        # Saturate all 6 http_sync worker threads
        for i in range(6):
            accepted = http_sync.submit_http_sync(
                f"bguser{i}",
                "canvas",
                blocking_sync,
                on_finished=lambda: bg_finished.wait(timeout=5.0),
            )
            assert accepted is True

        all_blocked_started.wait(timeout=5.0)
        snap = http_sync.snapshot()
        assert snap["running"] == http_sync.HTTP_SYNC_MAX_WORKERS

        # While http_sync is 100% saturated, run 20 interactive login operations
        latencies_ms: list[float] = []
        status_codes: list[int] = []
        for u in interactive_users:
            client = dashboard_app.app.test_client()
            with client.session_transaction() as sess:
                sess["username"] = u
                sess["_csrf_token"] = "test-csrf"

            t0 = time.perf_counter()
            resp = client.post(
                "/api/ketangpai/login-password",
                json={"account": u, "password": "pw"},
                headers={"X-CSRF-Token": "test-csrf"},
            )
            status_codes.append(resp.status_code)
            assert resp.status_code == 202, f"Expected 202, got {resp.status_code}: {resp.get_json()}"
            status_url = resp.get_json()["status_url"]

            deadline = time.perf_counter() + 2.0
            final = None
            while time.perf_counter() < deadline:
                poll = client.get(status_url)
                assert poll.status_code == 200
                body = poll.get_json()
                if body["state"] == "done":
                    final = body
                    break
                time.sleep(0.001)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            latencies_ms.append(elapsed_ms)

            assert final is not None
            assert final["result_status"] == 200
            assert final["result"]["ok"] is True

        # Verify 0 HTTP 429s and p95 < 50ms while http_sync remained 100% blocked
        assert 429 not in status_codes
        assert http_sync.snapshot()["running"] == http_sync.HTTP_SYNC_MAX_WORKERS
        sorted_lat = sorted(latencies_ms)
        p95 = sorted_lat[min(len(sorted_lat) - 1, math.ceil(0.95 * len(sorted_lat)) - 1)]
        assert p95 < 50.0, f"Interactive lane p95={p95:.2f}ms exceeded 50ms budget (all={sorted_lat})"
    finally:
        release_bg.set()
        try:
            bg_finished.wait(timeout=5.0)
        except threading.BrokenBarrierError:
            pass


# ===========================================================================
# 5. AsyncSyncWorker: Priority Queue, Guard, Fail-Closed & >=200 Concurrency
# ===========================================================================

class _SyntheticAdapter:
    """Synthetic async PlatformAdapter using httpx.AsyncClient + course_semaphore."""

    def __init__(
        self,
        platform: str,
        *,
        courses: int = 3,
        on_fetch_hook=None,
        capabilities: PlatformCapabilities | None = None,
    ):
        self.platform = platform
        self.courses = courses
        self.on_fetch_hook = on_fetch_hook
        self.capabilities = capabilities or PlatformCapabilities(
            supports_auto_renew=True,
            supports_async_http=True,
            max_course_concurrency=4,
        )
        self.per_account_in_flight: dict[str, int] = {}
        self.per_account_peak: dict[str, int] = {}

    async def fetch_items(
        self,
        credential: CredentialRecord,
        *,
        http_client: Any = None,
        course_semaphore: asyncio.Semaphore | None = None,
        now: datetime | None = None,
    ) -> list[NormalizedPlatformItem]:
        if self.on_fetch_hook is not None:
            res = self.on_fetch_hook(credential)
            if asyncio.iscoroutine(res):
                await res

        sem = course_semaphore or asyncio.Semaphore(4)

        async def _fetch_course(idx: int) -> NormalizedPlatformItem:
            async with sem:
                cur = self.per_account_in_flight.get(credential.account_id, 0) + 1
                self.per_account_in_flight[credential.account_id] = cur
                if cur > self.per_account_peak.get(credential.account_id, 0):
                    self.per_account_peak[credential.account_id] = cur
                try:
                    resp = await http_client.get(
                        f"https://mock.local/{self.platform}/{credential.account_id}/course/{idx}"
                    )
                    data = resp.json()
                    return NormalizedPlatformItem(
                        id=f"{self.platform}:{credential.account_id}:c{idx}",
                        platform=self.platform,
                        title=data["title"],
                        course=f"Course {idx}",
                        item_type="assignment",
                        remote_status="pending",
                        due_ts="2026-12-30",
                        due_date_only=True,
                    )
                finally:
                    self.per_account_in_flight[credential.account_id] -= 1

        return list(await asyncio.gather(*(_fetch_course(i) for i in range(self.courses))))

    async def renew_session(
        self,
        secret_payload: dict[str, Any],
        *,
        http_client: Any = None,
    ) -> dict[str, Any]:
        return {"token": f"renewed-{secret_payload.get('user', 'ok')}"}


def test_sync_worker_priority_queue_silent_skip_and_writeback_guard(tmp_path):
    _create_db_user(tmp_path, "acc-p0", "p0")
    _create_db_user(tmp_path, "acc-p1", "p1")
    _create_db_user(tmp_path, "acc-silent", "silent")
    _create_db_user(tmp_path, "acc-guard", "guard")

    vault = CredentialVault(tmp_path)
    for acc in ("acc-p0", "acc-p1", "acc-silent", "acc-guard"):
        vault.save_credentials(
            acc,
            "haoke",
            session_payload={"token": "ok"},
            connection_state="connected",
        )

    # Silent user without on_demand -> NOT enqueued
    assert enqueue_sync_job("acc-silent", "haoke", priority=PRIORITY_SILENT, user_tier="silent", data_dir=tmp_path) is None
    # Silent user WITH on_demand=True -> promoted to P0
    promoted = enqueue_sync_job(
        "acc-silent", "haoke", priority=PRIORITY_SILENT, user_tier="silent", on_demand=True, data_dir=tmp_path
    )
    assert promoted is not None and promoted["priority"] == PRIORITY_INTERACTIVE

    # Enqueue P1 first, then P0 -> P0 must be claimed before P1
    j_p1 = enqueue_sync_job("acc-p1", "haoke", priority=PRIORITY_AGENT, user_tier="agent", data_dir=tmp_path)
    j_p0 = enqueue_sync_job("acc-p0", "haoke", priority=PRIORITY_INTERACTIVE, user_tier="agent", data_dir=tmp_path)
    assert j_p1 is not None and j_p0 is not None

    repo = db.SyncJobRepo(tmp_path)
    pending = repo.list_pending()
    priorities = [j["priority"] for j in pending]
    assert priorities == sorted(priorities)
    assert pending[0]["priority"] == PRIORITY_INTERACTIVE
    assert pending[-1]["account_id"] == "acc-p1"

    # Seed existing cache for acc-guard so we can verify writeback guard preserves it
    prepo = db.PlatformRepo(tmp_path)
    prepo.upsert_items("acc-guard", "haoke", [{"id": "old-keep", "title": "Must Keep"}])

    # Mid-flight connection_revision change aborts writeback
    def mutate_revision_mid_flight(cred: CredentialRecord):
        if cred.account_id == "acc-guard":
            vault.save_credentials(
                "acc-guard",
                "haoke",
                session_payload={"token": "rotated"},
                connection_state="connected",
                bump_revision=True,
            )

    async def _handler(_method: str, _url: str) -> tuple[int, dict[str, Any]]:
        return 200, {"title": "Fresh Title"}

    transport = _build_mock_transport(_handler)
    adapter = _SyntheticAdapter("haoke", courses=10, on_fetch_hook=mutate_revision_mid_flight)
    assert isinstance(adapter, PlatformAdapter)

    enqueue_sync_job("acc-guard", "haoke", priority=PRIORITY_INTERACTIVE, data_dir=tmp_path)

    async def _run():
        async with AsyncSyncWorker(
            data_dir=tmp_path,
            global_concurrency=24,
            per_account_course_concurrency=4,
            adapters={"haoke": adapter},
            http_transport=transport,
        ) as worker:
            results = await worker.drain(batch_size=10)
            return results, worker.stats

    results, stats = asyncio.run(_run())
    by_acc = {r.account_id: r for r in results}

    # Guarded account aborted writeback & preserved old item
    assert by_acc["acc-guard"].status == "cancelled"
    assert by_acc["acc-guard"].error_code == "writeback_guard_mismatch"
    assert stats.guard_aborts == 1
    guard_items = prepo.list_items("acc-guard", "haoke")
    assert [it["id"] for it in guard_items] == ["old-keep"]

    # Other accounts succeeded & respected per-account course semaphore <= 4
    assert by_acc["acc-p0"].status == "succeeded"
    assert by_acc["acc-p1"].status == "succeeded"
    assert adapter.per_account_peak["acc-p0"] <= 4


def test_sync_worker_200_plus_concurrent_synthetic_async_sync(tmp_path):
    """Benchmark >=200 concurrent synthetic async sync jobs via httpx.MockTransport."""
    num_accounts = 60
    platforms = ("canvas", "haoke", "zhixuemeng", "ketangpai")
    total_jobs = num_accounts * len(platforms)  # 240 jobs >= 200

    vault = CredentialVault(tmp_path)
    for i in range(num_accounts):
        acc = f"bench-acc-{i:03d}"
        _create_db_user(tmp_path, acc)
        for plat in platforms:
            vault.save_credentials(
                acc,
                plat,
                session_payload={"token": f"tok-{i}-{plat}"},
                connection_state="connected",
            )
            enqueue_sync_job(acc, plat, priority=PRIORITY_AGENT, data_dir=tmp_path)

    in_flight_http = {"cur": 0, "peak": 0}

    async def _mock_handler(_method: str, url: str) -> tuple[int, dict[str, Any]]:
        in_flight_http["cur"] += 1
        if in_flight_http["cur"] > in_flight_http["peak"]:
            in_flight_http["peak"] = in_flight_http["cur"]
        try:
            await asyncio.sleep(0.03)
            return 200, {"title": f"Task for {url}"}
        finally:
            in_flight_http["cur"] -= 1

    transport = _build_mock_transport(_mock_handler)
    adapters = {plat: _SyntheticAdapter(plat, courses=2) for plat in platforms}

    async def _run_bench():
        t0 = time.perf_counter()
        async with AsyncSyncWorker(
            data_dir=tmp_path,
            global_concurrency=240,
            per_account_course_concurrency=4,
            adapters=adapters,
            http_transport=transport,
        ) as worker:
            results = await worker.run_once(batch_size=total_jobs)
            elapsed = time.perf_counter() - t0
            return results, worker.stats, elapsed

    results, stats, elapsed = asyncio.run(_run_bench())

    assert len(results) == total_jobs
    assert all(r.status == "succeeded" for r in results)
    assert stats.succeeded == total_jobs
    assert stats.failed == 0
    assert stats.cancelled == 0
    assert stats.peak_concurrency >= 200
    assert stats.total_items_synced == total_jobs * 2
    assert in_flight_http["peak"] >= 200
    # 240 concurrent 30ms requests should complete well under 10s (typically <1.5s)
    assert elapsed < 10.0


def test_sync_worker_fallback_transport_when_httpx_absent(tmp_path, monkeypatch):
    """Verify AsyncSyncWorker works identically via FallbackAsyncHttpClient when httpx is absent."""
    monkeypatch.setattr(sync_worker, "httpx", None)
    _create_db_user(tmp_path, "acc-fb", "fbuser")
    vault = CredentialVault(tmp_path)
    vault.save_credentials("acc-fb", "haoke", session_payload={"token": "ok"}, connection_state="connected")
    enqueue_sync_job("acc-fb", "haoke", priority=PRIORITY_INTERACTIVE, data_dir=tmp_path)

    async def _handler(_method: str, _url: str) -> tuple[int, dict[str, Any]]:
        return 200, {"title": "Fallback Task"}

    transport = _build_mock_transport(_handler, force_fallback=True)
    adapter = _SyntheticAdapter("haoke", courses=2)

    async def _run():
        async with AsyncSyncWorker(
            data_dir=tmp_path,
            adapters={"haoke": adapter},
            http_transport=transport,
        ) as worker:
            client = worker._ensure_http_client()
            assert isinstance(client, FallbackAsyncHttpClient)
            results = await worker.run_once(batch_size=5)
            return results, client

    results, client = asyncio.run(_run())
    assert len(results) == 1
    assert results[0].status == "succeeded"
    assert results[0].item_count == 2
    assert client.closed is True


@pytest.mark.skipif(httpx is None, reason="httpx is not installed")
def test_sync_worker_httpx_mock_transport_integration(tmp_path):
    """When httpx is installed, verify httpx.AsyncClient + httpx.MockTransport end-to-end."""
    _create_db_user(tmp_path, "acc-httpx", "httpxuser")
    vault = CredentialVault(tmp_path)
    vault.save_credentials("acc-httpx", "haoke", session_payload={"token": "ok"}, connection_state="connected")
    enqueue_sync_job("acc-httpx", "haoke", priority=PRIORITY_INTERACTIVE, data_dir=tmp_path)

    async def _handler(request: "httpx.Request") -> "httpx.Response":
        return httpx.Response(200, json={"title": f"HTTPX {request.url.path}"})

    transport = httpx.MockTransport(_handler)
    adapter = _SyntheticAdapter("haoke", courses=3)

    async def _run():
        async with AsyncSyncWorker(
            data_dir=tmp_path,
            adapters={"haoke": adapter},
            http_transport=transport,
        ) as worker:
            client = worker._ensure_http_client()
            assert isinstance(client, httpx.AsyncClient)
            return await worker.run_once(batch_size=5)

    results = asyncio.run(_run())
    assert len(results) == 1
    assert results[0].status == "succeeded"
    assert results[0].item_count == 3


# ===========================================================================
# 6. Six-Platform Adapter Registry & Bridge Behavior
# ===========================================================================

def test_default_adapters_registry_and_worker_auto_registration(tmp_path):
    adapters = build_default_adapters()
    assert tuple(adapters.keys()) == CANONICAL_PLATFORMS
    assert set(adapters.keys()) == {"canvas", "haoke", "zhixuemeng", "zhihuishu", "ketangpai", "tongjioj"}

    for platform_name, adapter in adapters.items():
        assert adapter.platform == platform_name
        assert isinstance(adapter, PlatformAdapter)
        assert adapter.capabilities.readonly is True
        assert adapter.capabilities.retention_days == 30

    assert adapters["canvas"].capabilities.supports_auto_renew is False
    assert adapters["haoke"].capabilities.supports_auto_renew is True
    assert adapters["zhixuemeng"].capabilities.supports_auto_renew is True
    assert adapters["ketangpai"].capabilities.supports_auto_renew is True
    assert adapters["zhihuishu"].capabilities.requires_browser_fallback is True
    assert adapters["tongjioj"].capabilities.supports_auto_renew is True

    # AsyncSyncWorker registers all 6 adapters by default when adapters=None
    worker = AsyncSyncWorker(data_dir=tmp_path)
    for platform_name in CANONICAL_PLATFORMS:
        assert worker.get_adapter(platform_name) is not None


def test_six_platform_adapters_bridge_fetch_and_reauth(tmp_path, monkeypatch):
    # 1. CanvasAdapter: fetch via async http_client + 401 -> ReauthRequiredError
    monkeypatch.setattr(canvas_auth, "validate_feed_url", lambda url: (True, None))
    monkeypatch.setattr(
        canvas_auth,
        "_parse_ical",
        lambda raw: [{"id": "canvas:assignment:1", "title": "HW 1", "course": "CS", "due_ts": "2026-12-30"}],
    )

    class _FakeAsyncClient:
        def __init__(self, status_code: int, text: str = "BEGIN:VCALENDAR"):
            self.status_code = status_code
            self.text = text

        async def get(self, url: str, **_kwargs: Any):
            return _FallbackResponse(self.status_code, text=self.text)

    canvas_cred = CredentialRecord(
        account_id="acc-1",
        platform="canvas",
        secret_payload={"calendar_feed_url": "https://canvas.tongji.edu.cn/feeds/user.ics"},
    )
    canvas_items = asyncio.run(CanvasAdapter().fetch_items(canvas_cred, http_client=_FakeAsyncClient(200)))
    assert len(canvas_items) == 1
    assert canvas_items[0].platform == "canvas"
    assert canvas_items[0].id == "canvas:assignment:1"

    with pytest.raises(ReauthRequiredError):
        asyncio.run(CanvasAdapter().fetch_items(canvas_cred, http_client=_FakeAsyncClient(401)))

    # 2. HaokeAdapter: fetch + HaokeAuthError -> AuthExpiredError + renew_session
    monkeypatch.setattr(
        haoke_client,
        "_fetch_all_todos",
        lambda tok: [{"id": 101, "title": "好课作业", "course": "高数", "item_type": "assignment", "remote_status": "pending"}]
        if tok == "fresh"
        else (_ for _ in ()).throw(haoke_client.HaokeAuthError("expired")),
    )
    monkeypatch.setattr(haoke_client, "_login", lambda user, pwd: "fresh" if (user, pwd) == ("u1", "p1") else None)
    hk_adapter = HaokeAdapter()
    with pytest.raises(AuthExpiredError):
        asyncio.run(hk_adapter.fetch_items(CredentialRecord("acc-1", "haoke", session_payload={"token": "old"})))
    renewed = asyncio.run(hk_adapter.renew_session({"username": "u1", "password": "p1"}))
    assert renewed == {"token": "fresh"}
    hk_items = asyncio.run(hk_adapter.fetch_items(CredentialRecord("acc-1", "haoke", session_payload=renewed)))
    assert [it.id for it in hk_items] == ["101"]

    # 3. ZhixuemengAdapter: JWT parse + active course scan
    jwt_payload = base64.urlsafe_b64encode(json.dumps({"username": "stu1"}).encode()).decode().rstrip("=")
    fake_jwt = f"hdr.{jwt_payload}.sig"

    class _MockResp:
        def __init__(self, status_code: int, data: dict[str, Any]):
            self.status_code = status_code
            self._data = data

        def json(self):
            return self._data

    monkeypatch.setattr(
        "platforms.adapters.requests.get",
        lambda *a, **kw: _MockResp(
            200,
            {"success": True, "result": {"records": [{"courseCode": "C1", "semester_dictText": "2026秋"}]}},
        ),
    )
    monkeypatch.setattr(
        zhixuemeng_client,
        "_scan_course",
        lambda tok, cc, session=None: [
            {"id": "zxm_1", "title": "智学盟作业", "course": "物理", "item_type": "assignment", "remote_status": "pending"}
        ],
    )
    zxm_items = asyncio.run(
        ZhixuemengAdapter().fetch_items(CredentialRecord("acc-1", "zhixuemeng", session_payload={"token": fake_jwt}))
    )
    assert [it.id for it in zxm_items] == ["zxm_1"]

    # 4. KetangpaiAdapter: fetch + partial course failure raises IncompleteSyncError (fail-closed)
    monkeypatch.setattr(
        ketangpai_client,
        "fetch_courses",
        lambda _u, session=None, token=None: {
            "ok": True,
            "courses": [{"id": "k1", "coursename": "线代", "fixTerm": "2026-1", "classending": "0"}],
        },
    )
    monkeypatch.setattr(
        ketangpai_client,
        "_scan_course_content",
        lambda tok, cid, cname, ctype, session=None: [
            {"id": f"ktp_{ctype}", "title": "课堂派任务", "course": cname, "item_type": "assignment", "remote_status": "pending"}
        ],
    )
    ktp_items = asyncio.run(
        KetangpaiAdapter().fetch_items(CredentialRecord("acc-1", "ketangpai", session_payload={"token": "ktp-tok"}))
    )
    assert {it.id for it in ktp_items} == {"ktp_4", "ktp_6"}

    monkeypatch.setattr(ketangpai_client, "_scan_course_content", lambda *a, **kw: None)
    with pytest.raises(IncompleteSyncError):
        asyncio.run(
            KetangpaiAdapter().fetch_items(CredentialRecord("acc-1", "ketangpai", session_payload={"token": "ktp-tok"}))
        )

    # 5. ZhihuishuAdapter: API fast path success + missing meta -> ReauthRequiredError
    monkeypatch.setattr(
        zhihuishu_browser,
        "fetch_assignments_via_api",
        lambda cookies, meta: type(
            "Res",
            (),
            {
                "ok": True,
                "partial": False,
                "failed_courses": [],
                "items": [{"id": "zhs_1", "title": "智慧树测验", "course": "马原", "item_type": "quiz", "remote_status": "pending"}],
            },
        )(),
    )
    zhs_items = asyncio.run(
        ZhihuishuAdapter().fetch_items(
            CredentialRecord(
                "acc-1",
                "zhihuishu",
                session_payload={"cookies": [{"name": "CASLOGC", "value": "v"}], "course_meta": [{"course": "马原"}]},
            )
        )
    )
    assert [it.id for it in zhs_items] == ["zhs_1"]
    with pytest.raises(ReauthRequiredError):
        asyncio.run(ZhihuishuAdapter().fetch_items(CredentialRecord("acc-1", "zhihuishu", session_payload={})))

    # 6. TongjiOJAdapter: read-only /index.php/assignments fetch only
    requested_urls: list[str] = []

    class _FakeOjSession:
        def __init__(self):
            self.cookies = {}

        def get(self, url: str, **_kwargs: Any):
            requested_urls.append(url)
            return type(
                "Resp",
                (),
                {"status_code": 200, "url": tongji_oj_client.OJ_ASSIGNMENTS_URL, "text": "<html></html>"},
            )()

        def close(self):
            pass

    monkeypatch.setattr(tongji_oj_client, "_oj_session", lambda: _FakeOjSession())
    monkeypatch.setattr(tongji_oj_client, "_restore_oj_cookies", lambda sess, c: None)
    monkeypatch.setattr(tongji_oj_client, "_is_oj_authenticated_response", lambda resp: True)
    monkeypatch.setattr(
        tongji_oj_client,
        "_scan_assignments_html",
        lambda html: (
            [{"id": "10", "name": "数据结构"}],
            [{"assignment_id": "99", "course_id": "10", "course": "数据结构", "title": "HW99", "problem_count": 2, "status": "open", "finish_time": "2099-12-31 23:59:00"}],
            set(),
            True,
        ),
    )
    oj_items = asyncio.run(
        TongjiOJAdapter().fetch_items(CredentialRecord("acc-1", "tongjioj", session_payload={"cookies": {"shjsession": "abc"}}))
    )
    assert requested_urls == [tongji_oj_client.OJ_ASSIGNMENTS_URL]
    assert [it.id for it in oj_items] == ["tjoj_99"]


# ===========================================================================
# 7. sync_worker.py CLI --once, Legacy Migration Guard & Graceful Stop
# ===========================================================================

def test_sync_worker_cli_once_processes_queued_job_and_exits_cleanly(tmp_path, monkeypatch, capsys):
    _create_db_user(tmp_path, "acc-cli", "cliuser")
    vault = CredentialVault(tmp_path)
    vault.save_credentials(
        "acc-cli",
        "haoke",
        session_payload={"token": "cli-tok"},
        connection_state="connected",
    )
    enqueue_sync_job("acc-cli", "haoke", priority=PRIORITY_INTERACTIVE, data_dir=tmp_path)

    monkeypatch.setattr(
        haoke_client,
        "_fetch_all_todos",
        lambda tok: [
            {"id": 777, "title": "CLI Synced Task", "course": "编译原理", "item_type": "assignment", "remote_status": "pending"}
        ],
    )

    rc = sync_worker.main(["--data-dir", str(tmp_path), "--once", "--poll-interval", "0.2", "--json-summary"])
    assert rc == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["ok"] is True
    assert summary["status"] == "completed"
    assert summary["processed"] == 1
    assert summary["succeeded"] == 1
    assert set(summary["adapters"]) == set(CANONICAL_PLATFORMS)

    synced = db.PlatformRepo(tmp_path).list_items("acc-cli", "haoke")
    assert [it["id"] for it in synced] == ["777"]


def test_sync_worker_cli_subprocess_and_legacy_json_guard(tmp_path):
    # Subprocess execution on empty data dir exits 0 and registers all 6 adapters
    empty_dir = tmp_path / "empty-data"
    empty_dir.mkdir()
    proc = subprocess.run(
        [sys.executable, "sync_worker.py", "--data-dir", str(empty_dir), "--once", "--json-summary"],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    summary = json.loads(proc.stdout)
    assert summary["ok"] is True
    assert summary["processed"] == 0
    assert set(summary["adapters"]) == set(CANONICAL_PLATFORMS)

    # Guard: legacy users.json without app.db must NOT create an empty app.db
    legacy_dir = tmp_path / "legacy-data"
    legacy_dir.mkdir()
    (legacy_dir / "users.json").write_text('{"alice": {"account_id": "acc1"}}', encoding="utf-8")
    proc_legacy = subprocess.run(
        [sys.executable, "sync_worker.py", "--data-dir", str(legacy_dir), "--once", "--json-summary"],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert proc_legacy.returncode == 0, proc_legacy.stderr
    legacy_summary = json.loads(proc_legacy.stdout)
    assert legacy_summary["status"] == "waiting_for_sqlite_migration"
    assert not (legacy_dir / "app.db").exists()


def test_sync_worker_run_forever_honors_graceful_stop(tmp_path):
    async def _run():
        async with AsyncSyncWorker(data_dir=tmp_path, adapters={}) as worker:
            loop = asyncio.get_running_loop()
            loop.call_later(0.05, worker.stop)
            t0 = time.perf_counter()
            await worker.run_forever(poll_interval=5.0)
            return time.perf_counter() - t0

    elapsed = asyncio.run(_run())
    assert elapsed < 1.5


def test_sync_worker_handles_schema_anomaly_and_structured_incomplete_sync(tmp_path):
    """Verify AsyncSyncWorker protects cache on SchemaAnomalyError and merges confirmed scopes on IncompleteSyncError."""
    _create_db_user(tmp_path, "acc-r3", "r3user")
    vault = CredentialVault(tmp_path)
    vault.save_credentials(
        "acc-r3",
        "haoke",
        session_payload={"token": "ok"},
        connection_state="connected",
    )
    prepo = db.PlatformRepo(tmp_path)
    prepo.upsert_items(
        "acc-r3",
        "haoke",
        [
            {"id": "c1_done", "title": "高数旧已交", "course": "高数", "course_id": "c1", "remote_status": "submitted"},
            {"id": "c2_keep", "title": "物理未确认", "course": "物理", "course_id": "c2", "remote_status": "pending", "due_ts": "2099-01-01T23:59:00+08:00"},
        ],
    )
    with db.transaction(tmp_path, immediate=True) as conn:
        conn.execute(
            "UPDATE platform_items SET missing_streak = 3 WHERE account_id = 'acc-r3' AND platform = 'haoke' AND item_id = 'c2_keep'"
        )
    prepo.upsert_sync_status(
        "acc-r3",
        "haoke",
        {
            "connection_state": "connected",
            "data_state": "fresh",
            "last_success_at": "2026-07-09T08:00:00Z",
        },
    )

    def _read_status_row():
        conn = db.get_connection(tmp_path)
        row = conn.execute(
            "SELECT * FROM platform_sync_status WHERE account_id = 'acc-r3' AND platform = 'haoke'"
        ).fetchone()
        return dict(row), json.loads(row["extra_json"] or "{}")

    class _ConfigurableAdapter:
        platform = "haoke"
        capabilities = PlatformCapabilities(supports_auto_renew=False, supports_async_http=True)

        def __init__(self, behavior):
            self._behavior = behavior

        async def fetch_items(self, credential, **kw):
            return self._behavior(credential)

        async def renew_session(self, secret_payload, **kw):
            raise ReauthRequiredError("unsupported")

    # 1. SchemaAnomalyError -> cache untouched, connection_state stays connected, last_success_at unchanged, sync_state=schema_anomaly
    enqueue_sync_job("acc-r3", "haoke", priority=PRIORITY_INTERACTIVE, data_dir=tmp_path)
    schema_adapter = _ConfigurableAdapter(
        lambda _c: (_ for _ in ()).throw(SchemaAnomalyError("返回登录页", code="http_200_html_login"))
    )

    async def _run_with(adapter):
        async with AsyncSyncWorker(data_dir=tmp_path, adapters={"haoke": adapter}, retry_base_seconds=0.01) as worker:
            return await worker.run_once(batch_size=5)

    res_schema = asyncio.run(_run_with(schema_adapter))
    assert len(res_schema) == 1
    assert res_schema[0].status == "failed"
    assert res_schema[0].sync_state == "schema_anomaly"
    assert res_schema[0].error_code == "http_200_html_login"
    row, extra = _read_status_row()
    assert row["connection_state"] == "connected"
    assert row["data_state"] == "cached"
    assert row["last_success_at"] == "2026-07-09T08:00:00Z"
    assert extra["sync_state"] == "schema_anomaly"
    assert extra["anomaly_code"] == "http_200_html_login"
    assert {it["id"] for it in prepo.list_items("acc-r3", "haoke")} == {"c1_done", "c2_keep"}

    # 2. Structured IncompleteSyncError -> updates confirmed c1, preserves unconfirmed c2 without advancing missing_streak or last_success_at
    with db.transaction(tmp_path, immediate=True) as conn:
        conn.execute("DELETE FROM sync_jobs WHERE account_id = 'acc-r3'")
    enqueue_sync_job("acc-r3", "haoke", priority=PRIORITY_INTERACTIVE, data_dir=tmp_path)
    partial_adapter = _ConfigurableAdapter(
        lambda _c: (_ for _ in ()).throw(
            IncompleteSyncError(
                "好课有 1 门课程尚未确认",
                code="haoke_incomplete_sync",
                failed_courses=["物理"],
                confirmed_scopes=[{"id": "c1", "name": "高数"}],
                unconfirmed_scopes=[{"id": "c2", "name": "物理", "reason": "超时", "error_code": "timeout"}],
                partial_items=[{"id": "c1_new", "title": "高数新作业", "course": "高数", "course_id": "c1", "remote_status": "pending", "due_ts": "2099-01-02T23:59:00+08:00"}],
                directory_confirmed=True,
                expected_scope_count=2,
            )
        )
    )
    res_partial = asyncio.run(_run_with(partial_adapter))
    assert len(res_partial) == 1
    assert res_partial[0].status == "failed"
    assert res_partial[0].sync_state == "partial_success"
    row2, extra2 = _read_status_row()
    assert row2["data_state"] == "partial"
    assert row2["last_success_at"] == "2026-07-09T08:00:00Z"
    assert extra2["sync_state"] == "partial_success"
    assert extra2["confirmed_scopes"] == [{"id": "c1", "name": "高数"}]
    assert extra2["unconfirmed_scopes"][0]["id"] == "c2"
    assert extra2["item_counts"]["preserved_unconfirmed"] == 1
    items_by_id = {it["id"]: it for it in prepo.list_items("acc-r3", "haoke")}
    assert set(items_by_id) == {"c1_new", "c2_keep"}
    assert items_by_id["c2_keep"]["missing_streak"] == 3

    # 3. Complete empty sync [] -> sync_state=complete_empty and advances last_success_at
    with db.transaction(tmp_path, immediate=True) as conn:
        conn.execute("DELETE FROM sync_jobs WHERE account_id = 'acc-r3'")
        conn.execute("DELETE FROM platform_items WHERE account_id = 'acc-r3'")
    enqueue_sync_job("acc-r3", "haoke", priority=PRIORITY_INTERACTIVE, data_dir=tmp_path)
    empty_adapter = _ConfigurableAdapter(lambda _c: [])
    res_empty = asyncio.run(_run_with(empty_adapter))
    assert len(res_empty) == 1
    assert res_empty[0].status == "succeeded"
    assert res_empty[0].sync_state == "complete_empty"
    row3, extra3 = _read_status_row()
    assert row3["data_state"] == "fresh"
    assert row3["last_success_at"] != "2026-07-09T08:00:00Z"
    assert extra3["sync_state"] == "complete_empty"
