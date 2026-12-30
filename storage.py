"""Small JSON storage helpers for user data files."""
import copy
import hashlib
import json
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
import weakref
from datetime import datetime, timezone
from pathlib import Path
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


class _ManagedLock:
    """Weak-referenceable wrapper around threading.RLock for path-level locking."""

    __slots__ = ("_lock", "__weakref__")

    def __init__(self):
        self._lock = threading.RLock()

    def acquire(self, blocking: bool = True, timeout: float = -1):
        return self._lock.acquire(blocking, timeout)

    def release(self):
        self._lock.release()

    def __enter__(self):
        self._lock.acquire()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self._lock.release()
        return False


_locks_guard = threading.Lock()
_path_locks: weakref.WeakValueDictionary[str, _ManagedLock] = weakref.WeakValueDictionary()
_proc_lock_counts: dict[str, int] = {}
_proc_lock_files: dict[str, any] = {}
logger = logging.getLogger(__name__)


def _notify_file_mutated(path: Path, *, data=None, deleted: bool = False) -> None:
    """Invalidate in-process caches when tracked registry/status files change."""
    name = path.name
    if name == "users.json":
        auth_mod = sys.modules.get("auth")
        if auth_mod is not None and hasattr(auth_mod, "invalidate_users_cache"):
            auth_mod.invalidate_users_cache(path)
        cg_mod = sys.modules.get("capacity_guard")
        if cg_mod is not None and hasattr(cg_mod, "notify_users_changed"):
            cg_mod.notify_users_changed(path.parent)
    elif name == "platform_sync_status.json":
        cg_mod = sys.modules.get("capacity_guard")
        if cg_mod is not None and hasattr(cg_mod, "notify_platform_status_changed"):
            cg_mod.notify_platform_status_changed(path, data=data, deleted=deleted)
    elif name == ".capacity_presence.json":
        cg_mod = sys.modules.get("capacity_guard")
        if cg_mod is not None and hasattr(cg_mod, "notify_presence_changed"):
            cg_mod.notify_presence_changed(path.parent)
    elif name in ("tongji_login_session.json", "zhihuishu_login_session.json", ".worker_browser_lease.json"):
        cg_mod = sys.modules.get("capacity_guard")
        if cg_mod is not None and hasattr(cg_mod, "notify_login_slots_changed"):
            cg_mod.notify_login_slots_changed(path)


@contextmanager
def _account_write(path):
    import auth
    with auth.storage_write(path):
        yield


def _recover_wal_for_path(path: Path) -> None:
    """Recover any pending per-account WAL BEFORE acquiring a per-file lock."""
    tx_wal_mod = sys.modules.get("tx_wal")
    if tx_wal_mod is None:
        p = path if path.is_absolute() else Path(os.path.abspath(os.fspath(path)))
        name = p.name
        if (
            not name
            or name in (".tx_wal.json", "agent_ledger_resync.json")
            or name.startswith(".")
            or name.endswith(".tmp")
            or name.endswith(".lock")
            or ".corrupt-" in name
            or p.parent.parent.name != "users"
        ):
            return
        if not (p.parent / ".tx_wal.json").exists():
            return
        import tx_wal as tx_wal_mod
    tx_wal_mod.ensure_recovered_for_path(path)


def delete_file(path):
    """Delete a known user file under the same identity guard as writes."""
    target = Path(path)
    with _account_write(target):
        _recover_wal_for_path(target)
        with _lock_for(target), interprocess_lock(target):
            target.unlink(missing_ok=True)
            _notify_file_mutated(target, deleted=True)

try:
    import msvcrt
except ImportError:
    msvcrt = None

try:
    import fcntl
except ImportError:
    fcntl = None


class JsonFileCorruptionError(RuntimeError):
    """Raised when a runtime JSON file cannot be decoded safely."""

    def __init__(self, path: Path):
        self.path = Path(path)
        super().__init__(f"Malformed JSON data file: {self.path}")


def _copy_default(default):
    return copy.deepcopy(default)


def _lock_key(path) -> str:
    raw = os.fspath(path)
    if os.path.isabs(raw) and ".." not in raw and "/./" not in raw and "\\.\\" not in raw:
        return os.path.normcase(raw)
    return os.path.normcase(os.path.abspath(raw))


def _lock_for(path: Path) -> _ManagedLock:
    key = _lock_key(path)
    with _locks_guard:
        lock = _path_locks.get(key)
        if lock is None:
            lock = _ManagedLock()
            _path_locks[key] = lock
        return lock


class _InterprocessLockContext:
    def __init__(self, path: Path, timeout: float = 30.0):
        self.path = Path(path)
        self.key = os.path.normcase(os.path.abspath(path))
        self.timeout = timeout
        self.lock_path = self.path.parent / f".{self.path.name}.lock"

    def __enter__(self):
        with _locks_guard:
            current_count = _proc_lock_counts.get(self.key, 0)
            if current_count > 0:
                _proc_lock_counts[self.key] = current_count + 1
                return self

        self.path.parent.mkdir(parents=True, exist_ok=True)
        f = open(self.lock_path, "a+b")
        fileno = f.fileno()
        start = time.time()
        while True:
            try:
                if msvcrt:
                    f.seek(0)
                    msvcrt.locking(fileno, msvcrt.LK_NBLCK, 1)
                    break
                elif fcntl:
                    fcntl.flock(fileno, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                else:
                    break
            except (BlockingIOError, PermissionError, OSError):
                if time.time() - start >= self.timeout:
                    try:
                        f.close()
                    except OSError:
                        pass
                    raise TimeoutError(f"Timed out waiting for file lock on {self.path}")
                time.sleep(0.02)

        with _locks_guard:
            _proc_lock_counts[self.key] = 1
            _proc_lock_files[self.key] = f
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        with _locks_guard:
            count = _proc_lock_counts.get(self.key, 0)
            if count > 1:
                _proc_lock_counts[self.key] = count - 1
                return
            _proc_lock_counts.pop(self.key, None)
            f = _proc_lock_files.pop(self.key, None)

        if f is not None:
            try:
                if msvcrt:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                elif fcntl:
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                f.close()
            except Exception:
                pass


def interprocess_lock(path: Path, timeout: float = 30.0):
    """Context manager for cross-process file locking."""
    return _InterprocessLockContext(path, timeout=timeout)


def _atomic_replace(src: Path, dst: Path) -> None:
    max_attempts = 10
    for attempt in range(max_attempts):
        try:
            os.replace(src, dst)
            return
        except (PermissionError, OSError):
            if attempt == max_attempts - 1:
                raise
            time.sleep(0.02 * (attempt + 1))


def _atomic_write_bytes(path: Path, data: bytes, *, fsync: bool = True) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_file_str = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )
    temp_path = Path(temp_file_str)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            if fsync:
                f.flush()
                os.fsync(f.fileno())
        _atomic_replace(temp_path, path)
    except Exception:
        try:
            if temp_path.exists():
                temp_path.unlink()
        except OSError:
            pass
        raise


def preserve_corrupt_file(path: Path) -> Path | None:
    """Preserve a timestamped `.corrupt-*` copy of a malformed/invalid JSON file."""
    target = Path(path)
    if not target.exists():
        return None
    modified_at = datetime.fromtimestamp(target.stat().st_mtime, timezone.utc)
    timestamp = modified_at.strftime("%Y%m%dT%H%M%S%fZ")
    backup = target.with_name(f"{target.name}.corrupt-{timestamp}")
    if not backup.exists():
        shutil.copy2(target, backup)
    logger.error("Malformed JSON file preserved at %s", backup)
    return backup


@dataclass
class StagedJson:
    """One pending replacement, serialized by the caller's account lock."""
    target: Path
    digest: str | None = None

    @property
    def pending(self):
        return self.target.with_name(f".{self.target.name}.pending")

    def publish(self):
        """A crash immediately after replace leaves only the matching target."""
        with _account_write(self.target), _lock_for(self.target):
            source = self.pending if self.pending.exists() else self.target
            if not source.exists() or hashlib.sha256(source.read_bytes()).hexdigest() != self.digest:
                preserve_corrupt_file(source)
                raise JsonFileCorruptionError(source)
            if source != self.target:
                _atomic_replace(source, self.target)
                _notify_file_mutated(self.target)


_staged_json: ContextVar[StagedJson | None] = ContextVar("staged_json", default=None)


@contextmanager
def stage_json_replacement(target: Path):
    """Divert only this callback's exact cache path until the WAL authorizes publication."""
    stage = StagedJson(target.absolute())
    token = _staged_json.set(stage)
    try:
        yield stage
        if not stage.digest:
            raise ValueError("Cache callback did not write the expected JSON file")
    finally:
        _staged_json.reset(token)


def read_json_file(path: Path, default):
    import auth
    if not isinstance(path, Path):
        path = Path(path)
    auth.check_storage_identity(path)
    _recover_wal_for_path(path)
    stage = _staged_json.get()
    if stage is not None and stage.digest and path.absolute() == stage.target:
        # A legacy ID migration may rewrite the cache before merging incoming rows.
        path = stage.pending
    with _lock_for(path):
        try:
            with open(path, "rb") as f:
                raw = f.read()
        except FileNotFoundError:
            return _copy_default(default)
        try:
            data = json.loads(raw)
            auth.check_storage_identity(path)
            return data
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            preserve_corrupt_file(path)
            raise JsonFileCorruptionError(path) from error


def write_json_file(path: Path, data, *, fsync: bool = True) -> None:
    path = Path(path)
    payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    with _account_write(path):
        _recover_wal_for_path(path)
        with _lock_for(path):
            stage = _staged_json.get()
            if stage is not None and path.absolute() == stage.target:
                _atomic_write_bytes(stage.pending, payload)
                stage.digest = hashlib.sha256(payload).hexdigest()
                return
            _atomic_write_bytes(path, payload, fsync=fsync)
            _notify_file_mutated(path, data=data)


def write_bytes_file(path: Path, data: bytes, *, fsync: bool = True) -> None:
    path = Path(path)
    with _account_write(path):
        _recover_wal_for_path(path)
        with _lock_for(path):
            _atomic_write_bytes(path, data, fsync=fsync)
            _notify_file_mutated(path)


def load_or_create_bytes(path: Path, create_value):
    path = Path(path)
    with _account_write(path):
        _recover_wal_for_path(path)
        with _lock_for(path):
            if path.exists():
                return path.read_bytes()
            value = create_value()
            write_bytes_file(path, value)
            return value


def locked_json_update(path: Path, default, update_fn):
    path = Path(path)
    with _account_write(path):
        _recover_wal_for_path(path)
        with _lock_for(path):
            with interprocess_lock(path):
                data = read_json_file(path, default)
                updated = update_fn(data)
                if updated is None:
                    updated = data
                write_json_file(path, updated)
                return updated

