"""Non-sensitive, per-user platform connection and synchronization metadata."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import threading
import time
from typing import Any, Callable
from uuid import uuid4

import agent_ledger
import auth
import sync_credibility
import tx_wal

from storage import (
    JsonFileCorruptionError, StagedJson, locked_json_update, preserve_corrupt_file,
    read_json_file, stage_json_replacement,
)
from user_paths import user_dir

_ORIG_LEDGER_RECORD = agent_ledger.record

PLATFORMS = sync_credibility.PLATFORMS
CONNECTION_STATES = set(sync_credibility.CONNECTION_STATES)
DATA_STATES = {"unavailable", "fresh", "partial", "cached", "stale"}
SYNC_STATES = sync_credibility.SYNC_STATES
SYNC_STATE_SET = sync_credibility.SYNC_STATE_SET
COMPLETE_SYNC_STATES = sync_credibility.COMPLETE_SYNC_STATES
CACHE_WRITABLE_SYNC_STATES = frozenset({"complete_success", "complete_empty", "partial_success"})
PARTIAL_ERROR_CODES = sync_credibility.PARTIAL_ERROR_CODES
CST = timezone(timedelta(hours=8))

_attempt_seq_lock = threading.Lock()
_last_attempt_seq = 0


def _path(username: str) -> Path:
    return user_dir(username) / "platform_sync_status.json"


def _now() -> str:
    return datetime.now(CST).isoformat()


def _monotonic_now(prev_ts: str | None) -> str:
    """Return an ISO-8601 Shanghai timestamp strictly later than ``prev_ts`` when valid."""
    now_dt = datetime.now(CST)
    if prev_ts and isinstance(prev_ts, str):
        try:
            prev_dt = datetime.fromisoformat(prev_ts.replace("Z", "+00:00"))
            if prev_dt.tzinfo is None:
                prev_dt = prev_dt.replace(tzinfo=CST)
            else:
                prev_dt = prev_dt.astimezone(CST)
            if now_dt <= prev_dt:
                now_dt = prev_dt + timedelta(microseconds=1)
        except ValueError:
            pass
    return now_dt.isoformat()


def begin_sync_attempt() -> tuple[int, str]:
    """Allocate a strictly monotonic attempt sequence number and Shanghai start ISO timestamp."""
    global _last_attempt_seq
    with _attempt_seq_lock:
        seq = max(time.time_ns(), _last_attempt_seq + 1)
        _last_attempt_seq = seq
    return seq, _now()


def _default_platform(platform: str | None = None) -> dict:
    scope_kind = (
        sync_credibility.PLATFORM_SCOPE_KINDS.get(platform, "course")
        if platform is not None
        else "course"
    )
    return {
        # Existing v1 fields (100% backward compatible)
        "connection_state": "unconfigured",
        "data_state": "unavailable",
        "connected_at": None,
        "disconnected_at": None,
        "last_attempt_at": None,
        "last_success_at": None,
        "consecutive_failures": 0,
        "error_code": None,
        "error_message": None,
        "calendar_eligible": False,
        "failed_courses": [],
        # R3 non-sensitive credibility fields (zero secrets/tokens/cookies/URLs)
        "sync_state": None,
        "last_complete_sync_at": None,
        "last_attempt_started_at": None,
        "last_attempt_seq": 0,
        "scope_kind": scope_kind,
        "directory_confirmed": None,
        "expected_scope_count": None,
        "confirmed_scopes": [],
        "unconfirmed_scopes": [],
        "item_counts": {
            "total": 0,
            "added": 0,
            "retained": 0,
            "preserved_unconfirmed": 0,
        },
        "anomaly_code": None,
        "anomaly_message": None,
        "next_retry_at": None,
    }


def _normalize_platform(value: dict | None, *, platform: str | None = None) -> dict:
    result = _default_platform(platform)
    if isinstance(value, dict):
        result.update({key: value.get(key) for key in result if key in value})

    if result["connection_state"] not in CONNECTION_STATES:
        result["connection_state"] = "unconfigured"
    if result["data_state"] not in DATA_STATES:
        result["data_state"] = "unavailable"
    if (
        not isinstance(result["consecutive_failures"], int)
        or isinstance(result["consecutive_failures"], bool)
        or result["consecutive_failures"] < 0
    ):
        result["consecutive_failures"] = 0
    result["calendar_eligible"] = bool(result["calendar_eligible"])

    if result["sync_state"] not in SYNC_STATE_SET:
        result["sync_state"] = None

    # Keep last_success_at and last_complete_sync_at aligned on legacy files
    if result["last_complete_sync_at"] is None and result["last_success_at"] is not None:
        result["last_complete_sync_at"] = result["last_success_at"]
    elif result["last_success_at"] is None and result["last_complete_sync_at"] is not None:
        result["last_success_at"] = result["last_complete_sync_at"]

    if (
        not isinstance(result["last_attempt_seq"], int)
        or isinstance(result["last_attempt_seq"], bool)
        or result["last_attempt_seq"] < 0
    ):
        result["last_attempt_seq"] = 0

    default_scope_kind = (
        sync_credibility.PLATFORM_SCOPE_KINDS.get(platform, "course")
        if platform is not None
        else "course"
    )
    if result["scope_kind"] not in ("course", "feed"):
        result["scope_kind"] = default_scope_kind

    raw_dir = result["directory_confirmed"]
    result["directory_confirmed"] = raw_dir if isinstance(raw_dir, bool) else None

    result["confirmed_scopes"] = sync_credibility._normalize_scopes(
        result.get("confirmed_scopes"), confirmed=True
    )
    result["unconfirmed_scopes"] = sync_credibility._normalize_scopes(
        result.get("unconfirmed_scopes"),
        confirmed=False,
        fallback_reason=result.get("error_message"),
        fallback_error_code=result.get("error_code"),
    )

    raw_failed = result.get("failed_courses")
    clean_failed = (
        [str(item) for item in raw_failed if item]
        if isinstance(raw_failed, list)
        else []
    )
    if not clean_failed and result["unconfirmed_scopes"]:
        clean_failed = [s["name"] or s["id"] for s in result["unconfirmed_scopes"]]
    result["failed_courses"] = clean_failed

    if result["directory_confirmed"] is False:
        # Directory fetch failure must NEVER misclassify expected courses as 0.
        result["expected_scope_count"] = None
    else:
        raw_expected = result.get("expected_scope_count")
        if isinstance(raw_expected, int) and not isinstance(raw_expected, bool) and raw_expected >= 0:
            result["expected_scope_count"] = raw_expected
        else:
            result["expected_scope_count"] = None

    result["item_counts"] = sync_credibility._normalize_item_counts(result.get("item_counts"))

    for key, max_len in (
        ("error_code", 80),
        ("error_message", 240),
        ("anomaly_code", 80),
        ("anomaly_message", 240),
        ("next_retry_at", 64),
        ("last_attempt_started_at", 64),
    ):
        val = result.get(key)
        result[key] = str(val)[:max_len] if val else None

    return result


def is_partial_status(status: dict | None) -> bool:
    if not isinstance(status, dict):
        return False
    return (
        status.get("sync_state") == "partial_success"
        or status.get("data_state") == "partial"
        or status.get("error_code") in PARTIAL_ERROR_CODES
    )


def validate_status_document(raw, path: Path) -> dict:
    if not sync_credibility.valid_status_document(raw):
        preserve_corrupt_file(path)
        raise JsonFileCorruptionError(path)
    return raw


def read_platforms(path: Path) -> dict:
    raw = read_json_file(path, {"version": 1, "platforms": {}})
    return validate_status_document(raw, path).get("platforms", {})


def load(username: str) -> dict:
    platforms = read_platforms(_path(username))
    return {
        "version": 1,
        "platforms": {
            platform: _normalize_platform(platforms.get(platform), platform=platform)
            for platform in PLATFORMS
        },
    }


def get(username: str, platform: str) -> dict:
    if platform not in PLATFORMS:
        raise ValueError("unsupported platform")
    return load(username)["platforms"][platform]


def update(username: str, platform: str, mutate) -> dict:
    if platform not in PLATFORMS:
        raise ValueError("unsupported platform")

    path = _path(username)

    def apply(raw):
        data = validate_status_document(raw, path)
        data["version"] = 1
        platforms = data.setdefault("platforms", {})
        value = _normalize_platform(platforms.get(platform), platform=platform)
        prev_success = value.get("last_success_at")
        prev_complete = value.get("last_complete_sync_at")
        updated = mutate(value) or value
        if isinstance(updated, dict):
            new_success = updated.get("last_success_at")
            new_complete = updated.get("last_complete_sync_at")
            if new_success != prev_success and new_complete == prev_complete:
                updated["last_complete_sync_at"] = new_success
            elif new_complete != prev_complete and new_success == prev_success:
                updated["last_success_at"] = new_complete
        platforms[platform] = _normalize_platform(updated, platform=platform)
        return data

    return locked_json_update(path, {"version": 1, "platforms": {}}, apply)["platforms"][platform]


def _record_agent_change(username, platform, status, **kwargs):
    agent_ledger.emit_platform_sync(username, platform, status, **kwargs)
    return status


def _status_stamp(status: dict) -> str:
    return max(
        (status.get(field) or "" for field in ("last_attempt_at", "connected_at", "disconnected_at")),
        default="",
    )


def _plan_ledger_publish(
    username: str,
    platform: str,
    next_status: dict,
    *,
    successful: bool,
    attempt: bool,
    actor: str = "system",
    staged_cache: StagedJson | None = None,
) -> tuple[dict, list[dict]]:
    """Pre-compute compact snapshot diff metadata and delta events before WAL write."""
    stamp = _status_stamp(next_status)
    health = agent_ledger._health(next_status)
    clean_actor = str(actor or "system")
    ledger_path = agent_ledger._path(username)
    current_state = agent_ledger._ensure_state(
        read_json_file(ledger_path, agent_ledger._empty()),
        ledger_path,
    )
    legacy_snaps = dict(current_state.get("snapshots") or {})
    legacy_keys = sorted(legacy_snaps.keys())
    prior_stamp = current_state["stamps"].get(platform, "")
    prior_health = current_state["health"].get(platform)
    stale_attempt = bool(
        (stamp and stamp < prior_stamp)
        or (attempt and stamp == prior_stamp and health == prior_health and not successful)
    )

    planned_events: list[dict] = []
    update_snapshot = False
    snapshot_empty = False
    removed_item_ids: list[str] = []
    next_missing: dict[str, int] = {}

    if not stale_attempt:
        if prior_health != health:
            if health in {"needs_reauth", "stale", "partial"} or (health == "disconnected" and prior_health):
                planned_events.append({
                    "kind": "raw",
                    "event": {
                        "type": "platform_offline",
                        "source": platform,
                        "actor": clean_actor,
                        "state": health,
                    },
                })
            if prior_health in {"needs_reauth", "stale", "partial", "disconnected"} and successful:
                planned_events.append({
                    "kind": "raw",
                    "event": {
                        "type": "platform_recovered",
                        "source": platform,
                        "actor": clean_actor,
                    },
                })

        if successful:
            if staged_cache is not None:
                snapshot = agent_ledger._snapshot(username, platform, cache_path=staged_cache.pending)
                if snapshot is None:
                    raise JsonFileCorruptionError(staged_cache.pending)
            else:
                snapshot = agent_ledger._snapshot(username, platform)
            if snapshot is not None:
                existing_snaps = agent_ledger._load_snapshots_store(username)
                prev_platform_snap = existing_snaps.get(platform)
                if prev_platform_snap is None and platform in legacy_snaps:
                    prev_platform_snap = legacy_snaps.get(platform)
                diff_tuples, next_plat_snap = agent_ledger._compute_snapshot_diff(
                    platform, snapshot, prev_platform_snap
                )
                update_snapshot = True
                snapshot_empty = len(snapshot) == 0
                next_missing = {str(k): int(v) for k, v in (next_plat_snap.get("missing") or {}).items()}
                for kind, fields in diff_tuples:
                    ev = {
                        "type": kind,
                        "source": platform,
                        "actor": clean_actor,
                        **fields,
                    }
                    if ev.get("id"):
                        ev["canonical_ref"] = agent_ledger.assignment_id(platform, ev["id"])
                    if kind == "assignment_removed" and ev.get("id"):
                        removed_item_ids.append(str(ev["id"]))
                    planned_events.append({"kind": "raw", "event": ev})
                removed_item_ids.sort()

    meta = {
        "stamp": stamp,
        "health": health,
        "successful": bool(successful),
        "attempt": bool(attempt),
        "actor": clean_actor,
        "update_snapshot": update_snapshot,
        "snapshot_empty": snapshot_empty,
        "removed_item_ids": removed_item_ids,
        "next_missing": next_missing,
        "legacy_snapshot_keys": legacy_keys,
    }
    return meta, planned_events


def _reset_platform_status_direct(username: str, platform: str, *, base_dir: Path | None = None) -> dict:
    """Reset one platform entry in platform_sync_status.json directly (safe inside outer WAL)."""
    if platform not in PLATFORMS:
        raise ValueError("unsupported platform")
    sync_path = (Path(base_dir) / "platform_sync_status.json") if base_dir is not None else _path(username)

    def apply(raw):
        data = validate_status_document(raw, sync_path)
        data["version"] = 1
        platforms = data.setdefault("platforms", {})
        platforms[platform] = _default_platform(platform)
        return data

    return locked_json_update(sync_path, {"version": 1, "platforms": {}}, apply)["platforms"][platform]


def mark_connected(username: str, platform: str) -> dict:
    if platform not in PLATFORMS:
        raise ValueError("unsupported platform")
    u_dir = user_dir(username)

    def plan():
        platforms = read_platforms(u_dir / "platform_sync_status.json")
        value = _normalize_platform(platforms.get(platform), platform=platform)
        was_not_connected = value["connection_state"] != "connected"
        was_degraded = (
            value["sync_state"] not in (None, "complete_success", "complete_empty")
            or int(value.get("consecutive_failures") or 0) > 0
            or value.get("error_code") is not None
            or value.get("error_message") is not None
            or value.get("anomaly_code") is not None
            or value.get("anomaly_message") is not None
            or bool(value.get("failed_courses"))
            or bool(value.get("unconfirmed_scopes"))
            or value.get("next_retry_at") is not None
            or value.get("data_state") == "partial"
            or value.get("directory_confirmed") is False
            or value.get("disconnected_at") is not None
        )
        if not was_not_connected and not was_degraded:
            return tx_wal.TxPlan(
                payload={"platform": platform, "status": value, "stamp": _status_stamp(value)},
                result=value,
                skip=True,
            )
        now_iso = _monotonic_now(_status_stamp(value))
        value["connected_at"] = now_iso
        if was_not_connected:
            value["calendar_eligible"] = False
        value["connection_state"] = "connected"
        value["disconnected_at"] = None
        value["sync_state"] = None
        value["consecutive_failures"] = 0
        value["directory_confirmed"] = None
        if value.get("data_state") == "partial":
            value["data_state"] = "cached" if value.get("last_complete_sync_at") else "unavailable"
        value["error_code"] = None
        value["error_message"] = None
        value["failed_courses"] = []
        value["unconfirmed_scopes"] = []
        value["anomaly_code"] = None
        value["anomaly_message"] = None
        value["next_retry_at"] = None
        next_status = _normalize_platform(value, platform=platform)
        return tx_wal.TxPlan(
            payload={"platform": platform, "status": next_status, "stamp": _status_stamp(next_status)},
            result=next_status,
        )

    return tx_wal.execute_tx(username, "platform_connect", plan_fn=plan, base_dir=u_dir)


def mark_disconnected(username: str, platform: str, has_cache: bool) -> dict:
    if platform not in PLATFORMS:
        raise ValueError("unsupported platform")
    u_dir = user_dir(username)

    def plan():
        platforms = read_platforms(u_dir / "platform_sync_status.json")
        value = _normalize_platform(platforms.get(platform), platform=platform)
        value["connection_state"] = "disconnected"
        value["disconnected_at"] = _monotonic_now(_status_stamp(value))
        value["data_state"] = "cached" if has_cache else "unavailable"
        value["calendar_eligible"] = False
        value["error_code"] = None
        value["error_message"] = None
        value["failed_courses"] = []
        value["unconfirmed_scopes"] = []
        value["anomaly_code"] = None
        value["anomaly_message"] = None
        value["next_retry_at"] = None
        next_status = _normalize_platform(value, platform=platform)
        ledger_meta, planned_events = _plan_ledger_publish(
            username,
            platform,
            next_status,
            successful=False,
            attempt=False,
            actor="system",
        )
        return tx_wal.TxPlan(
            payload={"mode": "disconnected", "platform": platform, "status": next_status, **ledger_meta},
            ledger_events=planned_events,
            result=next_status,
        )

    return tx_wal.execute_tx(username, "platform_disconnect", plan_fn=plan, base_dir=u_dir)


def mark_unconfigured(username: str, platform: str) -> dict:
    if platform not in PLATFORMS:
        raise ValueError("unsupported platform")
    u_dir = user_dir(username)

    def plan():
        # Preflight ledger & snapshots before clearing status
        ledger_path = agent_ledger._path(username)
        if ledger_path.exists():
            agent_ledger._ensure_state(read_json_file(ledger_path, agent_ledger._empty()), ledger_path)
        snap_path = agent_ledger._snapshots_path(username)
        if snap_path.exists():
            agent_ledger._load_snapshots_store(username)
        next_status = _default_platform(platform)
        return tx_wal.TxPlan(
            payload={"mode": "unconfigured", "platform": platform, "status": next_status},
            result=next_status,
        )

    return tx_wal.execute_tx(username, "platform_disconnect", plan_fn=plan, base_dir=u_dir)


def is_complete_result(result: dict) -> bool:
    if isinstance(result, sync_credibility.SyncOutcome):
        return result.is_complete
    if not isinstance(result, dict):
        return False
    evidence = [result]
    if result.get("committed") is True and isinstance(result.get("status"), dict):
        evidence.append(result["status"])
    complete = bool(result.get("ok"))
    for entry in evidence:
        if (entry.get("committed") is False or entry.get("ok") is False
                or entry.get("cached") or entry.get("stale") or entry.get("needs_reauth")
                or entry.get("code") in sync_credibility.AUTH_ERROR_CODES
                or entry.get("sync_complete") is False or entry.get("partial")
                or entry.get("directory_confirmed") is False
                or not sync_credibility.scopes_complete(
                    entry.get("expected_scope_count"), entry.get("confirmed_scopes"),
                    entry.get("unconfirmed_scopes") or entry.get("failed_courses"))):
            return False
        if entry.get("sync_state") is not None:
            if entry["sync_state"] not in COMPLETE_SYNC_STATES:
                return False
            complete = True
    return complete


def _apply_outcome_to_status(
    value: dict,
    platform: str,
    outcome: sync_credibility.SyncOutcome,
    *,
    effective_has_cache: bool,
    attempt_seq: int | None,
    attempt_started_at: str | None,
    preserve_scopes_on_missing: bool = False,
) -> dict:
    now_iso = _monotonic_now(_status_stamp(value))
    value["last_attempt_at"] = now_iso
    value["last_attempt_started_at"] = attempt_started_at or now_iso
    if attempt_seq is not None:
        value["last_attempt_seq"] = max(int(attempt_seq), int(value.get("last_attempt_seq") or 0))
    value["scope_kind"] = outcome.scope_kind or sync_credibility.PLATFORM_SCOPE_KINDS[platform]
    value["sync_state"] = outcome.sync_state
    value["directory_confirmed"] = outcome.directory_confirmed
    value["expected_scope_count"] = (
        None if outcome.directory_confirmed is False else outcome.expected_scope_count
    )
    if outcome.confirmed_scopes or not preserve_scopes_on_missing:
        value["confirmed_scopes"] = list(outcome.confirmed_scopes)
    value["unconfirmed_scopes"] = list(outcome.unconfirmed_scopes)
    value["failed_courses"] = [s["name"] or s["id"] for s in outcome.unconfirmed_scopes]

    if outcome.sync_state in COMPLETE_SYNC_STATES:
        value["connection_state"] = "connected"
        value["last_success_at"] = now_iso
        value["last_complete_sync_at"] = now_iso
        value["data_state"] = "fresh"
        value["consecutive_failures"] = 0
        value["error_code"] = None
        value["error_message"] = None
        value["anomaly_code"] = None
        value["anomaly_message"] = None
        value["next_retry_at"] = None
        value["unconfirmed_scopes"] = []
        value["failed_courses"] = []
        value["calendar_eligible"] = True
        value["item_counts"] = dict(outcome.item_counts)
    elif outcome.sync_state == "partial_success":
        value["connection_state"] = "connected"
        value["consecutive_failures"] = int(value.get("consecutive_failures") or 0) + 1
        value["data_state"] = "partial" if effective_has_cache else "unavailable"
        value["error_code"] = outcome.error_code or "sync_incomplete"
        value["error_message"] = (
            outcome.error_message or "部分课程同步失败，已保留未确认课程的上次数据"
        )[:240]
        value["anomaly_code"] = outcome.anomaly_code
        value["anomaly_message"] = outcome.anomaly_message[:240] if outcome.anomaly_message else None
        value["next_retry_at"] = outcome.next_retry_at
        value["item_counts"] = dict(outcome.item_counts)
    elif outcome.sync_state == "auth_expired":
        value["connection_state"] = "needs_reauth"
        value["consecutive_failures"] = int(value.get("consecutive_failures") or 0) + 1
        value["data_state"] = "cached" if effective_has_cache else "unavailable"
        value["error_code"] = outcome.error_code or "needs_reauth"
        value["error_message"] = (outcome.error_message or "登录态已失效，请重新登录")[:240]
        value["anomaly_code"] = None
        value["anomaly_message"] = None
        value["next_retry_at"] = None
    elif outcome.sync_state == "schema_anomaly":
        value["consecutive_failures"] = int(value.get("consecutive_failures") or 0) + 1
        value["data_state"] = "cached" if effective_has_cache else "unavailable"
        anomaly_code = outcome.anomaly_code or outcome.error_code or "schema_anomaly"
        anomaly_msg = (
            outcome.anomaly_message or outcome.error_message or "平台数据结构异常，已保留上次数据"
        )[:240]
        value["anomaly_code"] = anomaly_code
        value["anomaly_message"] = anomaly_msg
        value["error_code"] = outcome.error_code or anomaly_code
        value["error_message"] = (outcome.error_message or anomaly_msg)[:240]
        value["next_retry_at"] = outcome.next_retry_at
    else:
        # transient_failure
        value["consecutive_failures"] = int(value.get("consecutive_failures") or 0) + 1
        value["data_state"] = "cached" if effective_has_cache else "unavailable"
        value["error_code"] = outcome.error_code or "sync_failed"
        value["error_message"] = (outcome.error_message or "同步失败")[:240]
        value["anomaly_code"] = None
        value["anomaly_message"] = None
        value["next_retry_at"] = outcome.next_retry_at

    return _normalize_platform(value, platform=platform)


def record_sync_outcome(
    username: str,
    platform: str,
    outcome: sync_credibility.SyncOutcome,
    *,
    attempt_seq: int | None = None,
    attempt_started_at: str | None = None,
    has_cache: bool | None = None,
    actor: str = "system",
    base_dir: Path | None = None,
    _staged_cache: StagedJson | None = None,
) -> dict:
    """Persist a structured ``SyncOutcome`` via the ``platform_sync_publish`` WAL."""
    if platform not in PLATFORMS:
        raise ValueError("unsupported platform")
    if outcome.platform != platform:
        raise ValueError(f"outcome platform mismatch: expected {platform!r}, got {outcome.platform!r}")
    u_dir = Path(base_dir) if base_dir is not None else user_dir(username)
    effective_has_cache = bool(outcome.has_cache if has_cache is None else has_cache)

    def plan():
        platforms = read_platforms(u_dir / "platform_sync_status.json")
        value = _normalize_platform(platforms.get(platform), platform=platform)
        existing_seq = int(value.get("last_attempt_seq") or 0)
        if attempt_seq is not None and existing_seq > 0 and int(attempt_seq) <= existing_seq:
            return tx_wal.TxPlan(
                payload={"platform": platform, "status": value},
                result=value,
                skip=True,
            )
        next_status = _apply_outcome_to_status(
            value,
            platform,
            outcome,
            effective_has_cache=effective_has_cache,
            attempt_seq=attempt_seq,
            attempt_started_at=attempt_started_at,
        )
        ledger_meta, planned_events = _plan_ledger_publish(
            username,
            platform,
            next_status,
            successful=outcome.is_complete,
            attempt=True,
            actor=actor,
            staged_cache=_staged_cache,
        )
        return tx_wal.TxPlan(
            payload={
                "platform": platform,
                "status": next_status,
                "attempt_seq": next_status["last_attempt_seq"],
                **({"cache_digest": _staged_cache.digest} if _staged_cache else {}),
                **ledger_meta,
            },
            skip_secondary=_staged_cache is None,
            ledger_events=planned_events,
            result=next_status,
        )

    return tx_wal.execute_tx(username, "platform_sync_publish", plan_fn=plan, base_dir=u_dir)


def commit_sync_writeback(
    username: str,
    platform: str,
    *,
    attempt_seq: int,
    attempt_started_at: str | None,
    outcome: sync_credibility.SyncOutcome,
    write_cache_fn: Callable[[], Any] | None = None,
    expected_identity: Any = None,
    revision_check: Callable[[], bool] | None = None,
    actor: str = "system",
    base_dir: Path | None = None,
) -> dict[str, Any]:
    """Atomically guard and commit a platform sync attempt under one account lock.

    Enforces:
      (a) ``expected_identity`` matches ``auth.session_identity(username)`` and account is not deleting;
      (b) ``revision_check()`` is True (disconnect/reconnect mid-sync abort);
      (c) each positive attempt sequence can be published only once;
      (d) ``write_cache_fn()`` runs ONLY for ``complete_success`` / ``complete_empty`` / ``partial_success``
          (existing cache is strictly untouched on ``transient_failure`` / ``auth_expired`` / ``schema_anomaly``);
      (e) WAL-backed ``record_sync_outcome(...)`` updates ``platform_sync_status.json`` + ``agent_ledger``.
    """
    if platform not in PLATFORMS:
        raise ValueError("unsupported platform")
    if outcome.platform != platform:
        raise ValueError(f"outcome platform mismatch: expected {platform!r}, got {outcome.platform!r}")

    u_dir = Path(base_dir) if base_dir is not None else user_dir(username)
    resolved_data_dir = u_dir.parent.parent

    with auth.account_operation(username, data_dir=resolved_data_dir):
        tx_wal.ensure_recovered(username, data_dir=resolved_data_dir, base_dir=u_dir)

        if auth.account_deletion_in_progress(username, data_dir=resolved_data_dir):
            return {"committed": False, "ok": False, "reason": "identity_changed", "status": None, "cache_written": False}
        if expected_identity is not None and auth.session_identity(username) != expected_identity:
            return {"committed": False, "ok": False, "reason": "identity_changed", "status": None, "cache_written": False}
        if revision_check is not None and not revision_check():
            return {"committed": False, "ok": False, "reason": "revision_changed", "status": None, "cache_written": False}

        platforms = read_platforms(u_dir / "platform_sync_status.json")
        current = _normalize_platform(platforms.get(platform), platform=platform)
        existing_seq = int(current.get("last_attempt_seq") or 0)
        if existing_seq > 0 and int(attempt_seq) <= existing_seq:
            return {"committed": False, "ok": False, "reason": "stale_attempt", "status": current, "cache_written": False}

        stage = None
        cache_result = None
        try:
            if write_cache_fn is not None and outcome.sync_state in CACHE_WRITABLE_SYNC_STATES:
                with stage_json_replacement(u_dir / f"{platform}_cache.json") as stage:
                    cache_result = write_cache_fn()
            status = record_sync_outcome(
                username,
                platform,
                outcome,
                attempt_seq=int(attempt_seq),
                attempt_started_at=attempt_started_at,
                has_cache=stage is not None or outcome.has_cache,
                actor=actor,
                base_dir=u_dir,
                _staged_cache=stage,
            )
        finally:
            # Once the WAL exists, recovery owns the staged bytes.
            if stage and stage.digest and stage.pending.exists() and not (u_dir / tx_wal.WAL_FILENAME).exists():
                stage.pending.unlink(missing_ok=True)
        return {
            "committed": True,
            "ok": outcome.is_complete,
            "sync_state": outcome.sync_state,
            "reason": None,
            "status": status,
            "cache_written": stage is not None,
            "cache_result": cache_result,
        }


def record_result(
    username: str,
    platform: str,
    *,
    ok: bool,
    has_cache: bool,
    cached: bool = False,
    partial: bool = False,
    error_code: str | None = None,
    error_message: str | None = None,
    needs_reauth: bool = False,
    failed_courses: list[str] | None = None,
    sync_state: str | None = None,
    scope_kind: str | None = None,
    directory_confirmed: bool | None = None,
    expected_scope_count: int | None = None,
    confirmed_scopes: list[dict] | None = None,
    unconfirmed_scopes: list[dict] | None = None,
    item_counts: dict[str, int] | None = None,
    anomaly_code: str | None = None,
    anomaly_message: str | None = None,
    next_retry_at: str | None = None,
    attempt_seq: int | None = None,
    attempt_started_at: str | None = None,
    actor: str = "system",
) -> dict:
    """Record a real upstream attempt, never a cache-only read (backward-compatible wrapper)."""
    if platform not in PLATFORMS:
        raise ValueError("unsupported platform")

    is_partial = bool(
        partial
        or sync_state == "partial_success"
        or error_code in PARTIAL_ERROR_CODES
    )
    complete = bool(ok and not cached and not is_partial and not needs_reauth)

    if sync_state in SYNC_STATE_SET and (sync_state not in COMPLETE_SYNC_STATES or complete):
        resolved_state = str(sync_state)
    elif needs_reauth or error_code in sync_credibility.AUTH_ERROR_CODES:
        resolved_state = "auth_expired"
    elif anomaly_code or sync_credibility._is_schema_error_code(error_code):
        resolved_state = "schema_anomaly"
    elif is_partial:
        resolved_state = "partial_success"
    elif complete:
        resolved_state = "complete_success"
    else:
        resolved_state = "transient_failure"

    resolved_unconfirmed = (
        list(unconfirmed_scopes)
        if unconfirmed_scopes is not None
        else [
            {
                "id": str(course),
                "name": str(course),
                **({"reason": str(error_message)} if error_message else {}),
                **({"error_code": str(error_code)} if error_code else {}),
            }
            for course in (failed_courses or [])
            if course
        ]
    )

    outcome = sync_credibility.SyncOutcome(
        platform=platform,
        sync_state=resolved_state,
        has_cache=bool(has_cache),
        scope_kind=scope_kind,
        directory_confirmed=directory_confirmed,
        expected_scope_count=expected_scope_count,
        confirmed_scopes=list(confirmed_scopes or []),
        unconfirmed_scopes=resolved_unconfirmed,
        item_counts=dict(item_counts or {}),
        error_code=error_code,
        error_message=error_message,
        anomaly_code=anomaly_code,
        anomaly_message=anomaly_message,
        next_retry_at=next_retry_at,
        needs_reauth=bool(needs_reauth or resolved_state == "auth_expired"),
    )
    return record_sync_outcome(
        username,
        platform,
        outcome,
        attempt_seq=attempt_seq,
        attempt_started_at=attempt_started_at,
        has_cache=bool(has_cache),
        actor=actor,
    )


def response_sync(
    username: str,
    platform: str,
    *,
    connection_state: str | None = None,
    has_cache: bool = False,
    refreshing: bool = False,
    now: datetime | None = None,
) -> dict:
    """Return the unified evaluated credibility status (backward-compatible superset)."""
    status = get(username, platform)
    return sync_credibility.evaluate_platform(
        platform,
        status,
        now=now,
        connection_state_override=connection_state,
        has_cache=has_cache,
        refreshing=refreshing,
    )


def is_calendar_eligible(username: str, platform: str, *, legacy_default: bool = False) -> bool:
    """Use the legacy default only for sources with no recorded state."""
    return platform in calendar_eligible_sources(username, legacy_default=legacy_default)


def calendar_eligible_sources(username: str, *, legacy_default: bool = False) -> set[str]:
    platforms = read_platforms(_path(username))
    return {
        platform for platform in PLATFORMS
        if (
            _normalize_platform(platforms[platform], platform=platform)["calendar_eligible"]
            if platform in platforms else legacy_default
        )
    }


def _wal_apply_sync_status_primary(ctx: tx_wal.TxContext) -> dict:
    payload = ctx.payload
    platform = payload["platform"]
    target_status = _normalize_platform(payload["status"], platform=platform)
    sync_path = ctx.user_dir / "platform_sync_status.json"
    mode = payload.get("mode")
    target_stamp = payload.get("stamp") or _status_stamp(target_status)
    target_seq = int(payload.get("attempt_seq") or target_status.get("last_attempt_seq") or 0)

    def apply(raw):
        data = validate_status_document(raw, sync_path)
        data["version"] = 1
        platforms = data.setdefault("platforms", {})
        if mode != "unconfigured" and platform in platforms and isinstance(platforms[platform], dict):
            existing = _normalize_platform(platforms[platform], platform=platform)
            existing_seq = int(existing.get("last_attempt_seq") or 0)
            if target_seq > 0 and existing_seq > target_seq:
                return data
            existing_stamp = _status_stamp(existing)
            if existing_stamp and target_stamp and existing_stamp > target_stamp:
                return data
        platforms[platform] = target_status
        return data

    updated = locked_json_update(sync_path, {"version": 1, "platforms": {}}, apply)
    return updated["platforms"][platform]


def _wal_is_sync_status_applied(ctx: tx_wal.TxContext) -> bool:
    payload = ctx.payload
    platform = payload["platform"]
    sync_path = ctx.user_dir / "platform_sync_status.json"
    if not sync_path.exists():
        return False
    platforms = read_platforms(sync_path)
    if not isinstance(platforms, dict) or platform not in platforms:
        return False
    existing = _normalize_platform(platforms[platform], platform=platform)
    target_status = _normalize_platform(payload["status"], platform=platform)
    if payload.get("mode") == "unconfigured":
        return existing["connection_state"] == "unconfigured"
    existing_seq = int(existing.get("last_attempt_seq") or 0)
    target_seq = int(payload.get("attempt_seq") or target_status.get("last_attempt_seq") or 0)
    if target_seq > 0 and existing_seq > 0:
        if existing_seq > target_seq:
            return True
    existing_stamp = _status_stamp(existing)
    target_stamp = payload.get("stamp") or _status_stamp(target_status)
    return bool(existing_stamp and target_stamp and existing_stamp >= target_stamp)


def _wal_publish_cache(ctx: tx_wal.TxContext) -> None:
    digest = ctx.payload.get("cache_digest")
    if not digest:
        return  # Status-only attempt or a legacy WAL.
    platform = ctx.payload["platform"]
    if platform not in PLATFORMS:
        raise JsonFileCorruptionError(ctx.user_dir / tx_wal.WAL_FILENAME)
    if ctx.recovering:
        current = read_json_file(ctx.user_dir / "platform_sync_status.json", {})["platforms"][platform]
        if _status_stamp(current) > ctx.payload["stamp"]:
            return
    stage = StagedJson(ctx.user_dir / f"{platform}_cache.json", digest)
    stage.publish()
    if platform == "tongjioj":
        cache = read_json_file(stage.target, {})
        if isinstance(cache, dict) and isinstance(cache.get("courses"), list):
            locked_json_update(ctx.user_dir / "config.json", {},
                               lambda cfg: {**cfg, "tongjioj_courses": cache["courses"]})


def _apply_sync_snapshots_for_ledger(ctx: tx_wal.TxContext) -> None:
    payload = ctx.payload
    platform = payload["platform"]
    update_snapshot = bool(payload.get("update_snapshot"))
    legacy_keys = list(payload.get("legacy_snapshot_keys") or [])
    if not update_snapshot and not legacy_keys:
        return

    ledger_path = agent_ledger._path(ctx.username)
    snap_path = agent_ledger._snapshots_path(ctx.username)
    try:
        current_ledger = agent_ledger._ensure_state(
            read_json_file(ledger_path, agent_ledger._empty()),
            ledger_path,
        )
        stamp = payload.get("stamp") or ""
        if stamp and stamp < current_ledger["stamps"].get(platform, ""):
            return

        legacy_snaps = {}
        if legacy_keys and isinstance(current_ledger.get("snapshots"), dict):
            for k in legacy_keys:
                if k in current_ledger["snapshots"] and isinstance(current_ledger["snapshots"][k], dict):
                    legacy_snaps[k] = current_ledger["snapshots"][k]

        cache_snapshot = agent_ledger._snapshot(ctx.username, platform) if update_snapshot else None
        snapshot_empty = bool(payload.get("snapshot_empty"))
        removed_ids = set(payload.get("removed_item_ids") or [])
        next_missing = dict(payload.get("next_missing") or {})

        def save_snapshots(current):
            if not isinstance(current, dict):
                raise JsonFileCorruptionError(snap_path)
            snaps = dict(current)
            for src, data in legacy_snaps.items():
                if src not in snaps and isinstance(data, dict):
                    snaps[src] = data
            if update_snapshot and cache_snapshot is not None:
                existing_plat = snaps.get(platform)
                if not isinstance(existing_plat, dict):
                    snaps[platform] = {"items": dict(cache_snapshot), "missing": dict(next_missing)}
                else:
                    merged_items = dict(existing_plat.get("items") or {})
                    if not snapshot_empty:
                        for rid in removed_ids:
                            merged_items.pop(rid, None)
                        merged_items.update(cache_snapshot)
                    snaps[platform] = {"items": merged_items, "missing": dict(next_missing)}
            return snaps

        locked_json_update(snap_path, {}, save_snapshots)
    except Exception as exc:
        agent_ledger._fail_ledger_write(ctx.username, f"save_snapshots:{platform}", exc)


def _wal_apply_sync_ledger(ctx: tx_wal.TxContext) -> None:
    payload = ctx.payload
    platform = payload["platform"]
    if payload.get("mode") == "unconfigured":
        agent_ledger.clear_platform(ctx.username, platform)
        return

    if agent_ledger.record is not _ORIG_LEDGER_RECORD:
        agent_ledger.emit_platform_sync(
            ctx.username,
            platform,
            payload["status"],
            successful=bool(payload.get("successful")),
            attempt=bool(payload.get("attempt")),
            actor=payload.get("actor", "system"),
            tx_id=ctx.tx_id,
        )
        return

    # Persist agent_snapshots.json inside Step 3 (before agent_changes.json) so non-corruption
    # snapshot I/O failures respect suppress_ledger_error=True while corruption still fails closed.
    _apply_sync_snapshots_for_ledger(ctx)

    stamp = payload.get("stamp") or ""
    health = payload["health"]
    attempt = bool(payload.get("attempt"))
    legacy_keys = list(payload.get("legacy_snapshot_keys") or [])
    ledger_path = agent_ledger._path(ctx.username)
    applied_resync = {"epoch": None}

    def apply(raw_state):
        state = agent_ledger._ensure_state(raw_state, ledger_path)
        pending = agent_ledger._read_pending_resync(ctx.username)
        applied_resync["epoch"] = agent_ledger._apply_pending_resync(state, pending)
        if agent_ledger._is_tx_applied(state, ctx.tx_id):
            return state
        if stamp and stamp < state["stamps"].get(platform, ""):
            return state
        if (
            not ctx.ledger_events
            and attempt
            and stamp == state["stamps"].get(platform)
            and health == state["health"].get(platform)
        ):
            agent_ledger._mark_tx_applied(state, ctx.tx_id)
            return state
        state["epoch"] = state["epoch"] or uuid4().hex
        state["stamps"][platform] = stamp
        state["health"][platform] = health
        if legacy_keys and isinstance(state.get("snapshots"), dict):
            for key in legacy_keys:
                state["snapshots"].pop(key, None)
        now_utc = datetime.now(timezone.utc).isoformat()
        for idx, spec in enumerate(ctx.ledger_events):
            ev_body = dict(spec.get("event") or {})
            ev_id = spec.get("event_id") or f"{ctx.tx_id}:{idx}"
            if agent_ledger._is_tx_applied(state, None, ev_id):
                continue
            state["sequence"] += 1
            ev = {
                **ev_body,
                "seq": state["sequence"],
                "at": ev_body.get("at") or now_utc,
                "tx_id": ctx.tx_id,
                "event_id": ev_id,
            }
            state["events"].append(ev)
        agent_ledger._mark_tx_applied(state, ctx.tx_id)
        state["events"] = state["events"][-agent_ledger.MAX_EVENTS:]
        return state

    try:
        agent_ledger.locked_json_update(ledger_path, agent_ledger._empty(), apply)
    except Exception as exc:
        agent_ledger._fail_ledger_write(ctx.username, f"record:{platform}", exc)
    if applied_resync["epoch"]:
        agent_ledger._clear_pending_resync(ctx.username, applied_resync["epoch"])


tx_wal.register_handler(
    "platform_sync_publish",
    tx_wal.TxHandler(
        apply_primary=_wal_apply_sync_status_primary,
        apply_secondary=_wal_publish_cache,
        is_primary_applied=_wal_is_sync_status_applied,
        apply_ledger=_wal_apply_sync_ledger,
    ),
)
tx_wal.register_handler(
    "platform_disconnect",
    tx_wal.TxHandler(
        apply_primary=_wal_apply_sync_status_primary,
        is_primary_applied=_wal_is_sync_status_applied,
        apply_ledger=_wal_apply_sync_ledger,
    ),
)
tx_wal.register_handler(
    "platform_connect",
    tx_wal.TxHandler(
        apply_primary=_wal_apply_sync_status_primary,
        is_primary_applied=_wal_is_sync_status_applied,
    ),
)
