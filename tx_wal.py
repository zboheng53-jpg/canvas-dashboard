"""Lightweight per-account JSON Write-Ahead Log (WAL) with crash recovery.

Design invariants:
- JSON remains the sole authoritative store; at most one active WAL file
  (`data/users/<username>/.tx_wal.json`) exists per account at a time because
  account mutations serialize under `auth.account_operation(username)`.
- Lock ordering is strictly hierarchical to eliminate deadlocks:
    Level 1: maintenance_lock
    Level 2: account_profile_lock
    Level 3: auth.account_operation(username, data_dir=...)
    Level 4: storage._lock_for(path) -> interprocess_lock(path) (one file at a time)
- Happy path does 1 compact atomic WAL write + 1 unlink (no intermediate WAL
  rewrites between primary/secondary/ledger steps) to keep p95 overhead ~1-2ms.
- Recovery runs automatically on the next read or write for the account before
  taking any per-file lock, and is strictly idempotent across 100+ replays.
- Corrupt, wrong-shape, tampered-checksum, or cross-account WAL files fail
  closed: evidence is copied to `.tx_wal.json.corrupt-<ts>`, `.tx_wal.json` is
  left untouched on disk, and `JsonFileCorruptionError` is raised.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import importlib
import json
import logging
import os
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

import auth
from storage import (
    JsonFileCorruptionError,
    _atomic_write_bytes,
    _lock_for,
    preserve_corrupt_file,
    read_json_file,
)
import user_paths

logger = logging.getLogger(__name__)

WAL_FILENAME = ".tx_wal.json"
WAL_VERSION = 1

_WAL_SKIP_FILENAMES = frozenset({
    WAL_FILENAME,
    "agent_ledger_resync.json",
})

FAILPOINTS = frozenset({
    "before_wal_write",
    "after_wal_write",
    "before_primary_write",
    "after_primary_write",
    "before_secondary_write",
    "after_secondary_write",
    "before_ledger_write",
    "after_ledger_write",
    "during_recovery",
})


class SimulatedCrashError(BaseException):
    """Test-only abrupt crash signal (inherits BaseException so `except Exception` does not catch it)."""


@dataclass
class TxPlan:
    """Deterministic pre-computed intent produced under the account lock before persisting WAL."""

    payload: dict
    ledger_events: list[dict] = field(default_factory=list)
    expected_version: dict | None = None
    recovery_info: dict = field(default_factory=dict)
    result: Any = None
    skip: bool = False
    skip_secondary: bool = False


@dataclass
class TxContext:
    """Execution/recovery context passed to domain transaction handlers."""

    tx_id: str
    username: str
    user_dir: Path
    data_dir: Path
    op_type: str
    payload: dict
    expected_version: dict | None
    ledger_events: list[dict]
    recovery_info: dict
    steps: dict[str, str]
    recovering: bool = False
    result: Any = None


@dataclass(frozen=True)
class TxHandler:
    """Domain handler callbacks for a WAL operation type."""

    apply_primary: Callable[[TxContext], Any]
    apply_secondary: Callable[[TxContext], Any] | None = None
    is_primary_applied: Callable[[TxContext], bool] | None = None
    apply_ledger: Callable[[TxContext], Any] | None = None


_HANDLERS: dict[str, TxHandler] = {}
_LAZY_HANDLER_MODULES: dict[str, str] = {
    # Wave 2B personal & track domain
    "custom_todo_create": "services.workspace",
    "custom_todo_update": "services.workspace",
    "custom_todo_delete": "services.workspace",
    "custom_todos_purge_expired": "services.workspace",
    "clear_completed_todos": "services.workspace",
    "track_create": "project_store",
    "track_update": "project_store",
    "track_status": "project_store",
    "track_review": "project_store",
    "track_reorder": "project_store",
    "track_delete": "project_store",
    "track_steps_reorder": "project_store",
    "tag_create": "tag_store",
    "tag_rename": "tag_store",
    "tag_delete": "tag_store",
    "recurring_mutation": "recurring_todo_store",
    "schedule_mutation": "schedule_store",
    "agent_preferences_update": "routes.agent_v2",
    # Wave 2B platform & auth domain
    "platform_state_mutation": "platform_state",
    "platform_sync_publish": "platform_sync",
    "platform_disconnect": "platform_sync",
    "platform_connect": "platform_sync",
    "clear_platform_data": "app",
    "agent_token_index_sync": "agent_auth",
}

_active_wal_keys: ContextVar[frozenset[str]] = ContextVar("_active_wal_keys", default=frozenset())
_failpoint_hook: Callable[[str, dict], None] | None = None


def set_failpoint_hook(hook: Callable[[str, dict], None] | None) -> None:
    """Register or clear the failpoint test hook called at WAL write/recovery nodes."""
    global _failpoint_hook
    _failpoint_hook = hook


@contextmanager
def failpoint_hook(hook: Callable[[str, dict], None] | None):
    """Scoped context manager for test failpoint injection."""
    previous = _failpoint_hook
    set_failpoint_hook(hook)
    try:
        yield
    finally:
        set_failpoint_hook(previous)


def _trigger_failpoint(point: str, ctx: dict) -> None:
    hook = _failpoint_hook
    if hook is not None:
        hook(point, ctx)


def register_handler(
    op_type: str,
    handler: TxHandler | Callable[[TxContext], Any],
    *,
    secondary: Callable[[TxContext], Any] | None = None,
    is_primary_applied: Callable[[TxContext], bool] | None = None,
    apply_ledger: Callable[[TxContext], Any] | None = None,
) -> None:
    """Register an idempotent handler for `op_type`."""
    if not isinstance(op_type, str) or not op_type.strip():
        raise ValueError("op_type must be a non-empty string")
    if isinstance(handler, TxHandler):
        _HANDLERS[op_type] = handler
    elif callable(handler):
        _HANDLERS[op_type] = TxHandler(
            apply_primary=handler,
            apply_secondary=secondary,
            is_primary_applied=is_primary_applied,
            apply_ledger=apply_ledger,
        )
    else:
        raise TypeError("handler must be a TxHandler or callable")


def unregister_handler(op_type: str) -> None:
    """Remove a registered handler (primarily for test cleanup)."""
    _HANDLERS.pop(op_type, None)


def register_lazy_module(op_type: str, module_name: str) -> None:
    """Register a module to import automatically during cold recovery for `op_type`."""
    if not isinstance(op_type, str) or not op_type.strip():
        raise ValueError("op_type must be a non-empty string")
    if not isinstance(module_name, str) or not module_name.strip():
        raise ValueError("module_name must be a non-empty string")
    _LAZY_HANDLER_MODULES[op_type] = module_name


def _resolve_handler(op_type: str) -> TxHandler | None:
    handler = _HANDLERS.get(op_type)
    if handler is not None:
        return handler
    module_name = _LAZY_HANDLER_MODULES.get(op_type)
    if module_name:
        try:
            importlib.import_module(module_name)
        except Exception:
            logger.exception("Failed to lazily import WAL handler module %s for %s", module_name, op_type)
            return None
        return _HANDLERS.get(op_type)
    return None


def _user_dir_key(user_dir_path: Path) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(user_dir_path)))


@contextmanager
def _enter_wal_scope(user_dir_path: Path):
    key = _user_dir_key(user_dir_path)
    current = _active_wal_keys.get()
    token = _active_wal_keys.set(current | {key})
    try:
        yield
    finally:
        _active_wal_keys.reset(token)


@contextmanager
def skip_wal_recovery(user_dir_path: Path):
    """Temporarily bypass storage auto-recovery for `user_dir_path` on the current thread."""
    with _enter_wal_scope(user_dir_path):
        yield


def is_in_wal_scope(user_dir_path: Path) -> bool:
    return _user_dir_key(user_dir_path) in _active_wal_keys.get()


def _resolve_user_paths(
    username: str,
    *,
    data_dir: Path | None = None,
    base_dir: Path | None = None,
) -> tuple[Path, Path, Path]:
    """Return (user_dir_path, data_dir_path, wal_path) without unnecessary mkdir."""
    if base_dir is not None:
        u_dir = Path(base_dir)
        if not u_dir.is_absolute():
            u_dir = Path(os.path.abspath(os.fspath(u_dir)))
        resolved_data_dir = Path(data_dir) if data_dir is not None else u_dir.parent.parent
    elif data_dir is not None:
        resolved_data_dir = Path(data_dir)
        if not resolved_data_dir.is_absolute():
            resolved_data_dir = Path(os.path.abspath(os.fspath(resolved_data_dir)))
        u_dir = resolved_data_dir / "users" / username
    else:
        resolved_data_dir = Path(user_paths.DATA_DIR)
        if not resolved_data_dir.is_absolute():
            resolved_data_dir = Path(os.path.abspath(os.fspath(resolved_data_dir)))
        u_dir = resolved_data_dir / "users" / username
    return u_dir, resolved_data_dir, u_dir / WAL_FILENAME


def wal_path_for(username: str, *, data_dir: Path | None = None, base_dir: Path | None = None) -> Path:
    return _resolve_user_paths(username, data_dir=data_dir, base_dir=base_dir)[2]


def extract_user_context(path: Path | str) -> tuple[Path, str, Path] | None:
    """Return (user_dir_path, username, data_dir) if `path` is a direct file in `<data_dir>/users/<username>/`."""
    p = path if isinstance(path, Path) else Path(path)
    name = p.name
    if (
        not name
        or name in _WAL_SKIP_FILENAMES
        or name.startswith(".")
        or name.endswith(".tmp")
        or name.endswith(".lock")
        or ".corrupt-" in name
    ):
        return None
    if not p.is_absolute():
        p = Path(os.path.abspath(os.fspath(p)))
    parent = p.parent
    grandparent = parent.parent
    if grandparent.name != "users":
        return None
    username = parent.name
    if not username:
        return None
    return parent, username, grandparent.parent


def _compute_checksum(record: dict) -> str:
    body = {k: v for k, v in record.items() if k != "checksum"}
    canonical = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _serialize_wal_record(record: dict) -> bytes:
    with_checksum = {**record, "checksum": _compute_checksum(record)}
    return json.dumps(with_checksum, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _wal_fsync_enabled() -> bool:
    raw = os.environ.get("CANVAS_DASHBOARD_WAL_FSYNC")
    if raw is None:
        return True
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def _write_wal_record(wal_path: Path, record: dict) -> dict:
    stamped = {**record, "checksum": _compute_checksum(record)}
    raw = json.dumps(stamped, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with _lock_for(wal_path):
        _atomic_write_bytes(wal_path, raw, fsync=_wal_fsync_enabled())
    return stamped


def _best_effort_update_wal_steps(
    wal_path: Path,
    record: dict,
    *,
    primary: str | None = None,
    secondary: str | None = None,
    ledger: str | None = None,
    status: str | None = None,
) -> None:
    try:
        updated = dict(record)
        steps = dict(updated.get("steps") or {})
        if primary is not None:
            steps["primary"] = primary
        if secondary is not None:
            steps["secondary"] = secondary
        if ledger is not None:
            steps["ledger"] = ledger
        updated["steps"] = steps
        if status is not None:
            updated["status"] = status
        updated["updated_at"] = datetime.now(timezone.utc).isoformat()
        _write_wal_record(wal_path, updated)
    except Exception:
        logger.warning("Unable to update WAL step markers at %s; retaining existing WAL", wal_path)


def _fail_corrupt_wal(wal_path: Path, reason: str) -> None:
    preserve_corrupt_file(wal_path)
    logger.error("Refusing corrupt/invalid WAL at %s: %s", wal_path, reason)
    raise JsonFileCorruptionError(wal_path)


def _lookup_account_record(username: str, data_dir: Path) -> dict | None:
    users_file = data_dir / "users.json"
    if not users_file.exists():
        return None
    return auth._record(username, data_dir=data_dir)


def _check_write_identity(username: str, data_dir: Path) -> tuple[str | None, int | None]:
    """Validate active operation identity/write_check and return (account_id, session_version)."""
    auth.check_operation_identity(username, strict=True)
    expected = auth._operation_identity.get()
    if expected and expected[0] == username and expected[2] and not expected[2]():
        raise auth.AccountIdentityChanged("平台连接已变更，旧任务已取消")
    if auth.account_deletion_in_progress(username, data_dir=data_dir):
        raise auth.AccountIdentityChanged("账户正在删除中，无法写入")

    acct = _lookup_account_record(username, data_dir)
    if acct is not None:
        if acct.get("status") != "active":
            raise auth.AccountIdentityChanged("账户状态已变更，请重新登录")
        return acct.get("account_id"), acct.get("session_version")
    return None, None


def _validate_wal_record(
    raw: Any,
    wal_path: Path,
    *,
    expected_username: str,
    data_dir: Path,
) -> tuple[dict, TxHandler]:
    if not isinstance(raw, dict):
        _fail_corrupt_wal(wal_path, "top-level WAL payload is not a JSON object")
    if raw.get("wal_version") != WAL_VERSION:
        _fail_corrupt_wal(wal_path, f"unsupported wal_version={raw.get('wal_version')!r}")
    tx_id = raw.get("tx_id")
    if not isinstance(tx_id, str) or not tx_id.strip():
        _fail_corrupt_wal(wal_path, "missing or invalid tx_id")
    wal_user = raw.get("username")
    if not isinstance(wal_user, str) or wal_user != expected_username:
        _fail_corrupt_wal(
            wal_path,
            f"cross-account username mismatch: expected={expected_username!r}, wal={wal_user!r}",
        )
    op_type = raw.get("op_type")
    if not isinstance(op_type, str) or not op_type.strip():
        _fail_corrupt_wal(wal_path, "missing or invalid op_type")
    if not isinstance(raw.get("payload"), dict):
        _fail_corrupt_wal(wal_path, "payload must be an object")
    ledger_events = raw.get("ledger_events")
    if not isinstance(ledger_events, list) or any(not isinstance(ev, dict) for ev in ledger_events):
        _fail_corrupt_wal(wal_path, "ledger_events must be a list of objects")
    steps = raw.get("steps")
    if not isinstance(steps, dict):
        _fail_corrupt_wal(wal_path, "steps must be an object")
    recovery_info = raw.get("recovery_info")
    if not isinstance(recovery_info, dict):
        _fail_corrupt_wal(wal_path, "recovery_info must be an object")
    expected_version = raw.get("expected_version")
    if expected_version is not None and not isinstance(expected_version, dict):
        _fail_corrupt_wal(wal_path, "expected_version must be an object or null")

    checksum = raw.get("checksum")
    if not isinstance(checksum, str) or not checksum or checksum != _compute_checksum(raw):
        _fail_corrupt_wal(wal_path, "WAL checksum mismatch")

    # Cross-account immutable identity verification
    wal_account_id = raw.get("account_id")
    if wal_account_id is not None and (not isinstance(wal_account_id, str) or not wal_account_id.strip()):
        _fail_corrupt_wal(wal_path, "invalid account_id in WAL")
    acct = _lookup_account_record(expected_username, data_dir)
    if wal_account_id is not None:
        if acct is None or acct.get("status") != "active" or acct.get("account_id") != wal_account_id:
            _fail_corrupt_wal(
                wal_path,
                f"account_id mismatch or inactive account for {expected_username!r}",
            )
    elif acct is not None and acct.get("account_id"):
        _fail_corrupt_wal(
            wal_path,
            f"WAL missing account_id for registered account {expected_username!r}",
        )

    handler = _resolve_handler(op_type)
    if handler is None:
        _fail_corrupt_wal(wal_path, f"unknown WAL op_type={op_type!r}")
    return raw, handler


def _apply_default_ledger(ctx: TxContext) -> None:
    if not ctx.ledger_events:
        return
    import agent_ledger

    agent_ledger.record_batch(ctx.username, ctx.ledger_events, tx_id=ctx.tx_id)


def _stamp_ledger_events(tx_id: str, events: list[dict]) -> list[dict]:
    stamped = []
    for idx, ev in enumerate(events):
        copy_ev = dict(ev)
        copy_ev.setdefault("event_id", f"{tx_id}:{idx}")
        copy_ev["tx_id"] = tx_id
        stamped.append(copy_ev)
    return stamped


def has_pending_wal(
    username: str,
    *,
    data_dir: Path | None = None,
    base_dir: Path | None = None,
) -> bool:
    return wal_path_for(username, data_dir=data_dir, base_dir=base_dir).exists()


def recover_pending_tx(
    username: str,
    *,
    data_dir: Path | None = None,
    base_dir: Path | None = None,
    suppress_ledger_error: bool = False,
) -> bool:
    """Recover an unfinished WAL transaction for `username` inside the account lock.

    Returns True when no WAL was pending or recovery completed and removed the WAL.
    Returns False ONLY when `suppress_ledger_error=True` and the ledger step could
    not be flushed (WAL remains retained on disk for later recovery).
    Raises `JsonFileCorruptionError` (fail-closed) on any corrupt/invalid WAL or
    corrupt ledger/entity file.
    """
    u_dir, resolved_data_dir, wal_path = _resolve_user_paths(
        username, data_dir=data_dir, base_dir=base_dir
    )
    if not wal_path.exists():
        return True
    if is_in_wal_scope(u_dir):
        return True

    with auth.account_operation(username, data_dir=resolved_data_dir):
        if not wal_path.exists():
            return True
        with _enter_wal_scope(u_dir):
            raw = read_json_file(wal_path, None)
            if raw is None and not wal_path.exists():
                return True
            record, handler = _validate_wal_record(
                raw,
                wal_path,
                expected_username=username,
                data_dir=resolved_data_dir,
            )
            steps = dict(record.get("steps") or {})
            ctx = TxContext(
                tx_id=record["tx_id"],
                username=username,
                user_dir=u_dir,
                data_dir=resolved_data_dir,
                op_type=record["op_type"],
                payload=dict(record["payload"]),
                expected_version=dict(record["expected_version"]) if record.get("expected_version") is not None else None,
                ledger_events=[dict(ev) for ev in record["ledger_events"]],
                recovery_info=dict(record["recovery_info"]),
                steps=steps,
                recovering=True,
            )
            fp_base = {"tx_id": ctx.tx_id, "username": username, "op_type": ctx.op_type, "recovering": True}
            _trigger_failpoint("during_recovery", {**fp_base, "stage": "start"})

            # The ledger commits last. Replaying earlier steps of a committed
            # transaction could undo later edits, including a subsequent delete.
            if steps.get("ledger") == "pending" and (ctx.ledger_events or ctx.op_type == "platform_sync_publish"):
                import agent_ledger

                ledger_path = u_dir / "agent_changes.json"
                ledger = agent_ledger._ensure_state(read_json_file(ledger_path, {}), ledger_path)
                if agent_ledger._is_tx_applied(ledger, ctx.tx_id):
                    steps.update(primary="done", secondary="done", ledger="done")

            if steps.get("primary") != "done":
                _trigger_failpoint("during_recovery", {**fp_base, "stage": "primary"})
                handler.apply_primary(ctx)

            if handler.apply_secondary is not None and steps.get("secondary") not in ("done", "skipped"):
                _trigger_failpoint("during_recovery", {**fp_base, "stage": "secondary"})
                handler.apply_secondary(ctx)

            needs_ledger = (handler.apply_ledger is not None or bool(ctx.ledger_events)) and steps.get("ledger") not in ("done", "skipped")
            if needs_ledger:
                _trigger_failpoint("during_recovery", {**fp_base, "stage": "ledger"})
                try:
                    if handler.apply_ledger is not None:
                        handler.apply_ledger(ctx)
                    else:
                        _apply_default_ledger(ctx)
                except JsonFileCorruptionError:
                    raise
                except Exception as exc:
                    _best_effort_update_wal_steps(
                        wal_path,
                        record,
                        primary="done",
                        secondary="skipped" if steps.get("secondary") == "skipped" else "done",
                        ledger="failed",
                        status="ledger_pending",
                    )
                    if suppress_ledger_error:
                        logger.warning(
                            "Deferred WAL ledger recovery for %s (tx=%s): %s",
                            username,
                            ctx.tx_id,
                            exc,
                        )
                        return False
                    raise

            _trigger_failpoint("during_recovery", {**fp_base, "stage": "before_unlink"})
            wal_path.unlink(missing_ok=True)
            return True


def ensure_recovered(
    username: str,
    *,
    data_dir: Path | None = None,
    base_dir: Path | None = None,
    suppress_ledger_error: bool = False,
) -> bool:
    """Fast-path check + recovery for `username`. Zero locks when no WAL exists."""
    u_dir, resolved_data_dir, wal_path = _resolve_user_paths(
        username, data_dir=data_dir, base_dir=base_dir
    )
    if is_in_wal_scope(u_dir) or not wal_path.exists():
        return True
    return recover_pending_tx(
        username,
        data_dir=resolved_data_dir,
        base_dir=u_dir,
        suppress_ledger_error=suppress_ledger_error,
    )


def ensure_recovered_for_path(path: Path | str) -> bool:
    """Storage-layer hook called BEFORE acquiring any per-file lock.

    O(1) zero-lock fast path for non-user paths, WAL/resync files, active WAL
    re-entry, and normal accounts with no pending `.tx_wal.json`.
    """
    extracted = extract_user_context(path)
    if extracted is None:
        return True
    u_dir, username, data_dir = extracted
    if is_in_wal_scope(u_dir):
        return True
    if not (u_dir / WAL_FILENAME).exists():
        return True
    return recover_pending_tx(username, data_dir=data_dir, base_dir=u_dir)


def execute_tx(
    username: str,
    op_type: str,
    *,
    plan_fn: Callable[[], TxPlan | None],
    data_dir: Path | None = None,
    base_dir: Path | None = None,
) -> Any:
    """Execute a crash-recoverable WAL transaction for `username`.

    Flow:
      1. Acquire `auth.account_operation(username)`
      2. Recover any pending `.tx_wal.json` before proceeding
      3. Validate immutable account identity & run read-only `plan_fn()`
      4. Persist compact `.tx_wal.json` (1 atomic write)
      5. Apply primary entity write (rolls back WAL on pre-apply runtime error)
      6. Apply optional secondary writes (retains WAL on failure)
      7. Apply idempotent ledger writes (retains WAL & marks resync on failure)
      8. Unlink `.tx_wal.json` and return result
    """
    handler = _resolve_handler(op_type)
    if handler is None:
        raise ValueError(f"Unregistered WAL op_type: {op_type}")

    u_dir, resolved_data_dir, wal_path = _resolve_user_paths(
        username, data_dir=data_dir, base_dir=base_dir
    )

    with auth.account_operation(username, data_dir=resolved_data_dir):
        if wal_path.exists():
            recover_pending_tx(username, data_dir=resolved_data_dir, base_dir=u_dir)

        account_id, session_version = _check_write_identity(username, resolved_data_dir)
        u_dir.mkdir(parents=True, exist_ok=True)

        plan = plan_fn()
        if plan is None:
            return None
        if plan.skip:
            return plan.result

        tx_id = f"tx_{uuid4().hex}"
        now_utc = datetime.now(timezone.utc).isoformat()
        stamped_events = _stamp_ledger_events(tx_id, plan.ledger_events)
        has_secondary = handler.apply_secondary is not None and not plan.skip_secondary
        has_ledger = handler.apply_ledger is not None or bool(stamped_events)
        steps = {
            "primary": "pending",
            "secondary": "pending" if has_secondary else "skipped",
            "ledger": "pending" if has_ledger else "skipped",
        }
        record = {
            "wal_version": WAL_VERSION,
            "tx_id": tx_id,
            "username": username,
            "account_id": account_id,
            "session_version": session_version,
            "op_type": op_type,
            "status": "prepared",
            "created_at": now_utc,
            "updated_at": now_utc,
            "expected_version": dict(plan.expected_version) if plan.expected_version is not None else None,
            "payload": dict(plan.payload),
            "ledger_events": stamped_events,
            "recovery_info": dict(plan.recovery_info),
            "steps": steps,
        }
        ctx = TxContext(
            tx_id=tx_id,
            username=username,
            user_dir=u_dir,
            data_dir=resolved_data_dir,
            op_type=op_type,
            payload=dict(plan.payload),
            expected_version=dict(plan.expected_version) if plan.expected_version is not None else None,
            ledger_events=stamped_events,
            recovery_info=dict(plan.recovery_info),
            steps=dict(steps),
            recovering=False,
            result=plan.result,
        )
        fp_ctx = {"tx_id": tx_id, "username": username, "op_type": op_type, "recovering": False}

        with _enter_wal_scope(u_dir):
            _trigger_failpoint("before_wal_write", fp_ctx)
            record = _write_wal_record(wal_path, record)
            _trigger_failpoint("after_wal_write", fp_ctx)

            # Step 1: Primary entity write
            try:
                _trigger_failpoint("before_primary_write", fp_ctx)
                primary_res = handler.apply_primary(ctx)
                if primary_res is not None:
                    ctx.result = primary_res
            except JsonFileCorruptionError:
                # Corrupt primary file failed during read before write; never leave
                # a WAL behind that could skip primary and emit phantom side effects.
                wal_path.unlink(missing_ok=True)
                raise
            except Exception:
                applied_state: bool | None = False
                if handler.is_primary_applied is not None:
                    try:
                        applied_state = bool(handler.is_primary_applied(ctx))
                    except Exception:
                        applied_state = None
                if applied_state is False:
                    wal_path.unlink(missing_ok=True)
                elif applied_state is True:
                    _best_effort_update_wal_steps(
                        wal_path, record, primary="done", status="recovering"
                    )
                else:
                    # Uncertain whether primary landed -> retain WAL with primary="pending"
                    # so recovery re-runs the idempotent apply_primary instead of skipping it.
                    _best_effort_update_wal_steps(
                        wal_path, record, primary="pending", status="recovering"
                    )
                raise
            _trigger_failpoint("after_primary_write", fp_ctx)

            # Step 2: Optional secondary writes
            if has_secondary:
                try:
                    _trigger_failpoint("before_secondary_write", fp_ctx)
                    sec_res = handler.apply_secondary(ctx)
                    if sec_res is not None:
                        ctx.result = sec_res
                except Exception:
                    _best_effort_update_wal_steps(
                        wal_path,
                        record,
                        primary="done",
                        secondary="failed",
                        status="recovering",
                    )
                    raise
                _trigger_failpoint("after_secondary_write", fp_ctx)

            # Step 3: Idempotent Agent ledger writes
            if has_ledger:
                try:
                    _trigger_failpoint("before_ledger_write", fp_ctx)
                    if handler.apply_ledger is not None:
                        handler.apply_ledger(ctx)
                    else:
                        _apply_default_ledger(ctx)
                except JsonFileCorruptionError:
                    _best_effort_update_wal_steps(
                        wal_path,
                        record,
                        primary="done",
                        secondary=("done" if has_secondary else "skipped"),
                        ledger="failed",
                        status="ledger_pending",
                    )
                    raise
                except Exception as exc:
                    _best_effort_update_wal_steps(
                        wal_path,
                        record,
                        primary="done",
                        secondary=("done" if has_secondary else "skipped"),
                        ledger="failed",
                        status="ledger_pending",
                    )
                    import agent_ledger
                    if not isinstance(exc, agent_ledger.LedgerWriteError):
                        agent_ledger.mark_resync_required(
                            username,
                            reason=f"wal_ledger:{op_type}:{type(exc).__name__}",
                        )
                        raise agent_ledger.LedgerWriteError(
                            f"Agent ledger write failed during WAL tx {tx_id}: {exc}"
                        ) from exc
                    raise
                _trigger_failpoint("after_ledger_write", fp_ctx)

            # Step 4: Commit by removing WAL file
            wal_path.unlink(missing_ok=True)
            return ctx.result
