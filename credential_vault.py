"""Unified encrypted credential vault with HKDF-SHA256 per-account/platform key derivation.

Features:
- Master key stored at ``<DATA_DIR>/.encryption_key`` (dynamically resolved per data_dir).
- Per-(account_id, platform) symmetric keys derived via:
    HKDF-SHA256(ikm=master_key, salt=account_id, info=f"cred:{platform}")
  encoded as urlsafe base64 for Fernet authenticated encryption.
- Backward-compatible decryption of legacy global Fernet ciphertexts with
  optional lazy upgrade to HKDF-derived v2 ciphertexts.
- Standard auth/sync exception hierarchy and ``run_with_reauth`` /
  ``run_with_reauth_async`` middleware for transparent session renewal and
  ``needs_reauth`` state transitions.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
import inspect
import json
import logging
from pathlib import Path
from typing import Any, Awaitable, Callable, TypeVar

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

import db
from storage import load_or_create_bytes
from time_semantics import now_utc_iso

logger = logging.getLogger(__name__)

T = TypeVar("T")

KEY_FILENAME = ".encryption_key"
V2_PREFIX = "v2:"
KEY_VERSION_LEGACY = 1
KEY_VERSION_HKDF = 2

CONNECTION_STATES = frozenset({
    "unconfigured",
    "connected",
    "disconnected",
    "needs_reauth",
})


# ---------------------------------------------------------------------------
# Standard Auth & Sync Exception Hierarchy
# ---------------------------------------------------------------------------

class CredentialVaultError(RuntimeError):
    """Base error for credential vault and platform authentication."""

    def __init__(self, message: str = "", *, code: str = "credential_error"):
        super().__init__(message)
        self.code = code


class AuthExpiredError(CredentialVaultError):
    """Raised when a platform session/token has expired (may be auto-renewed)."""

    def __init__(self, message: str = "登录会话已过期", *, code: str = "auth_expired"):
        super().__init__(message, code=code)


class ReauthRequiredError(CredentialVaultError):
    """Raised when automatic renewal is unavailable or failed; user must re-login."""

    def __init__(self, message: str = "登录状态已失效，请重新认证", *, code: str = "needs_reauth"):
        super().__init__(message, code=code)


class UpstreamTransientError(CredentialVaultError):
    """Raised on temporary upstream network/5xx/rate-limit failures (retryable)."""

    def __init__(
        self,
        message: str = "平台服务暂时不可用",
        *,
        code: str = "upstream_transient",
        retry_after: float | None = None,
    ):
        super().__init__(message, code=code)
        self.retry_after = retry_after


class SchemaAnomalyError(CredentialVaultError):
    """Raised when an upstream platform returns unexpected HTML/login pages,
    renamed fields, or malformed payload structures (must protect old cache)."""

    def __init__(
        self,
        message: str = "平台数据结构异常，已保留上次数据",
        *,
        code: str = "schema_anomaly",
        anomaly_code: str | None = None,
        detail: str | None = None,
    ):
        super().__init__(message, code=code)
        self.anomaly_code = anomaly_code or code
        self.detail = detail


class IncompleteSyncError(CredentialVaultError):
    """Raised on partial or fail-closed incomplete sync (must not wipe cache)."""

    def __init__(
        self,
        message: str = "同步结果不完整，已保留旧缓存",
        *,
        code: str = "incomplete_sync",
        failed_courses: list[str] | None = None,
        confirmed_scopes: list[dict[str, Any]] | None = None,
        unconfirmed_scopes: list[dict[str, Any]] | None = None,
        partial_items: list[Any] | None = None,
        directory_confirmed: bool | None = None,
        expected_scope_count: int | None = None,
        anomaly_code: str | None = None,
    ):
        super().__init__(message, code=code)
        self.confirmed_scopes: list[dict[str, Any]] = [
            dict(scope) for scope in (confirmed_scopes or []) if isinstance(scope, dict)
        ]
        self.unconfirmed_scopes: list[dict[str, Any]] = [
            dict(scope) for scope in (unconfirmed_scopes or []) if isinstance(scope, dict)
        ]
        if failed_courses is not None:
            self.failed_courses = [str(course) for course in failed_courses if course]
        else:
            self.failed_courses = [
                str(scope.get("name") or scope.get("id") or "")
                for scope in self.unconfirmed_scopes
                if scope.get("name") or scope.get("id")
            ]
        self.partial_items: list[Any] = list(partial_items) if partial_items is not None else []
        self.directory_confirmed = directory_confirmed
        self.expected_scope_count = expected_scope_count
        self.anomaly_code = anomaly_code


# ---------------------------------------------------------------------------
# Key Management & HKDF-SHA256 Derivation
# ---------------------------------------------------------------------------

def get_master_key(data_dir: Path | str | None = None) -> bytes:
    """Load or create the master key at ``<DATA_DIR>/.encryption_key``."""
    resolved_dir = db.resolve_data_dir(data_dir)
    key_file = resolved_dir / KEY_FILENAME
    return load_or_create_bytes(key_file, Fernet.generate_key)


def derive_platform_fernet_key(
    master_key: bytes,
    account_id: str,
    platform: str,
) -> bytes:
    """Derive an isolated 32-byte Fernet key for (account_id, platform) via HKDF-SHA256."""
    if not account_id or not platform:
        raise ValueError("account_id and platform must be non-empty")
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=str(account_id).encode("utf-8"),
        info=f"cred:{platform}".encode("utf-8"),
    )
    derived = hkdf.derive(master_key)
    return base64.urlsafe_b64encode(derived)


def encrypt_text(
    account_id: str,
    platform: str,
    plaintext: str,
    *,
    data_dir: Path | str | None = None,
    master_key: bytes | None = None,
) -> str:
    """Encrypt a UTF-8 string using the derived HKDF key and tag with ``v2:``."""
    mkm = master_key if master_key is not None else get_master_key(data_dir)
    derived_key = derive_platform_fernet_key(mkm, account_id, platform)
    token = Fernet(derived_key).encrypt(plaintext.encode("utf-8")).decode("ascii")
    return f"{V2_PREFIX}{token}"


def decrypt_text(
    account_id: str,
    platform: str,
    ciphertext: str,
    *,
    data_dir: Path | str | None = None,
    master_key: bytes | None = None,
) -> tuple[str, bool]:
    """Decrypt ciphertext and return ``(plaintext, is_legacy)``.

    - Ciphertexts prefixed with ``v2:`` are strictly decrypted with the
      HKDF-derived key for ``(account_id, platform)`` (never falling back to
      the legacy global key, preserving strict cross-account isolation).
    - Legacy unprefixed ciphertexts fall back to the global Fernet master key
      and return ``is_legacy=True`` so callers can lazily upgrade them.
    """
    mkm = master_key if master_key is not None else get_master_key(data_dir)
    derived_key = derive_platform_fernet_key(mkm, account_id, platform)

    if ciphertext.startswith(V2_PREFIX):
        raw_token = ciphertext[len(V2_PREFIX):].encode("ascii")
        plain = Fernet(derived_key).decrypt(raw_token).decode("utf-8")
        return plain, False

    raw_token = ciphertext.encode("ascii")
    # Try HKDF key first in case an unprefixed v2 token was passed
    try:
        plain = Fernet(derived_key).decrypt(raw_token).decode("utf-8")
        return plain, False
    except InvalidToken:
        pass

    # Backward compatibility: legacy global Fernet key
    plain = Fernet(mkm).decrypt(raw_token).decode("utf-8")
    return plain, True


def encrypt_payload(
    account_id: str,
    platform: str,
    payload: dict[str, Any],
    *,
    data_dir: Path | str | None = None,
    master_key: bytes | None = None,
) -> str:
    """Serialize a JSON payload dict and encrypt it with the account+platform HKDF key."""
    serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return encrypt_text(account_id, platform, serialized, data_dir=data_dir, master_key=master_key)


def decrypt_payload(
    account_id: str,
    platform: str,
    ciphertext: str | None,
    *,
    data_dir: Path | str | None = None,
    master_key: bytes | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    """Decrypt a JSON payload dict (or legacy plain string wrapped as ``{"value": ...}``)."""
    if not ciphertext:
        return None, False
    plain, is_legacy = decrypt_text(
        account_id,
        platform,
        ciphertext,
        data_dir=data_dir,
        master_key=master_key,
    )
    try:
        parsed = json.loads(plain)
        if isinstance(parsed, dict):
            return parsed, is_legacy
        return {"value": parsed}, is_legacy
    except json.JSONDecodeError:
        return {"value": plain}, is_legacy


# ---------------------------------------------------------------------------
# Credential Record & Vault Repository
# ---------------------------------------------------------------------------

@dataclass
class CredentialRecord:
    account_id: str
    platform: str
    secret_payload: dict[str, Any] | None = None
    session_payload: dict[str, Any] | None = None
    auto_renew: bool = False
    connection_revision: int = 0
    key_version: int = KEY_VERSION_HKDF
    connection_state: str = "unconfigured"
    updated_at: str | None = None
    error_code: str | None = None
    error_message: str | None = None

    @property
    def can_auto_renew(self) -> bool:
        return bool(self.auto_renew and self.secret_payload)


class CredentialVault:
    """Unified credential storage & lifecycle manager backed by ``db.PlatformRepo``."""

    def __init__(self, data_dir: Path | str | None = None):
        self._data_dir = data_dir
        self._repo = db.PlatformRepo(data_dir)

    @property
    def data_dir(self) -> Path:
        return db.resolve_data_dir(self._data_dir)

    def _validate_state(self, connection_state: str) -> str:
        if connection_state not in CONNECTION_STATES:
            raise ValueError(f"Invalid connection_state: {connection_state!r}")
        return connection_state

    def get(
        self,
        account_id: str,
        platform: str,
        *,
        lazy_upgrade: bool = True,
    ) -> CredentialRecord:
        """Read and decrypt credentials + sync connection state for (account_id, platform).

        If legacy global-Fernet ciphertexts are encountered and ``lazy_upgrade=True``,
        they are transparently re-encrypted with the account+platform HKDF key and
        persisted without incrementing ``connection_revision``.
        """
        cred_row = self._repo.get_credentials(account_id, platform)
        status_row = self._repo.get_sync_status(account_id, platform)

        if cred_row is None:
            return CredentialRecord(
                account_id=account_id,
                platform=platform,
                secret_payload=None,
                session_payload=None,
                auto_renew=False,
                connection_revision=0,
                key_version=KEY_VERSION_HKDF,
                connection_state=status_row.get("connection_state", "unconfigured"),
                updated_at=None,
                error_code=status_row.get("error_code"),
                error_message=status_row.get("error_message"),
            )

        mkm = get_master_key(self._data_dir)
        secret_payload, secret_legacy = decrypt_payload(
            account_id,
            platform,
            cred_row.get("secret_payload_enc"),
            data_dir=self._data_dir,
            master_key=mkm,
        )
        session_payload, session_legacy = decrypt_payload(
            account_id,
            platform,
            cred_row.get("session_payload_enc"),
            data_dir=self._data_dir,
            master_key=mkm,
        )

        key_version = int(cred_row.get("key_version", KEY_VERSION_LEGACY))
        if lazy_upgrade and (secret_legacy or session_legacy or key_version < KEY_VERSION_HKDF):
            new_sec = (
                encrypt_payload(account_id, platform, secret_payload, data_dir=self._data_dir, master_key=mkm)
                if secret_payload is not None
                else None
            )
            new_sess = (
                encrypt_payload(account_id, platform, session_payload, data_dir=self._data_dir, master_key=mkm)
                if session_payload is not None
                else None
            )
            self._write_raw_credentials(
                account_id,
                platform,
                secret_payload_enc=new_sec,
                session_payload_enc=new_sess,
                auto_renew=bool(cred_row.get("auto_renew", False)),
                key_version=KEY_VERSION_HKDF,
                bump_revision=False,
            )
            key_version = KEY_VERSION_HKDF

        return CredentialRecord(
            account_id=account_id,
            platform=platform,
            secret_payload=secret_payload,
            session_payload=session_payload,
            auto_renew=bool(cred_row.get("auto_renew", False)),
            connection_revision=int(cred_row.get("connection_revision", 0)),
            key_version=key_version,
            connection_state=status_row.get("connection_state", "unconfigured"),
            updated_at=cred_row.get("updated_at"),
            error_code=status_row.get("error_code"),
            error_message=status_row.get("error_message"),
        )

    def _write_raw_credentials(
        self,
        account_id: str,
        platform: str,
        *,
        secret_payload_enc: str | None,
        session_payload_enc: str | None,
        auto_renew: bool,
        key_version: int,
        bump_revision: bool,
    ) -> dict[str, Any]:
        now = now_utc_iso()
        with db.transaction(self._data_dir, immediate=True) as conn:
            existing = conn.execute(
                "SELECT connection_revision FROM platform_credentials WHERE account_id = ? AND platform = ?",
                (account_id, platform),
            ).fetchone()
            rev = int(existing["connection_revision"]) if existing is not None else 0
            if bump_revision:
                rev += 1
            conn.execute(
                """
                INSERT OR REPLACE INTO platform_credentials
                    (account_id, platform, secret_payload_enc, session_payload_enc,
                     connection_revision, key_version, auto_renew, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    account_id,
                    platform,
                    secret_payload_enc,
                    session_payload_enc,
                    rev,
                    int(key_version),
                    1 if auto_renew else 0,
                    now,
                ),
            )
        return self._repo.get_credentials(account_id, platform) or {}

    def save_credentials(
        self,
        account_id: str,
        platform: str,
        *,
        secret_payload: dict[str, Any] | None = None,
        session_payload: dict[str, Any] | None = None,
        auto_renew: bool | None = None,
        connection_state: str | None = None,
        bump_revision: bool = True,
        clear_secret: bool = False,
        clear_session: bool = False,
    ) -> CredentialRecord:
        """Persist encrypted credentials and optionally update connection_state."""
        existing = self._repo.get_credentials(account_id, platform)
        mkm = get_master_key(self._data_dir)

        if clear_secret:
            sec_enc = None
        elif secret_payload is not None:
            sec_enc = encrypt_payload(account_id, platform, secret_payload, data_dir=self._data_dir, master_key=mkm)
        else:
            sec_enc = existing["secret_payload_enc"] if existing else None

        if clear_session:
            sess_enc = None
        elif session_payload is not None:
            sess_enc = encrypt_payload(account_id, platform, session_payload, data_dir=self._data_dir, master_key=mkm)
        else:
            sess_enc = existing["session_payload_enc"] if existing else None

        renew_flag = bool(auto_renew) if auto_renew is not None else bool(existing["auto_renew"] if existing else False)

        self._write_raw_credentials(
            account_id,
            platform,
            secret_payload_enc=sec_enc,
            session_payload_enc=sess_enc,
            auto_renew=renew_flag,
            key_version=KEY_VERSION_HKDF,
            bump_revision=bump_revision,
        )

        if connection_state is not None:
            self.set_connection_state(account_id, platform, connection_state)

        return self.get(account_id, platform, lazy_upgrade=False)

    def update_session(
        self,
        account_id: str,
        platform: str,
        session_payload: dict[str, Any],
        *,
        bump_revision: bool = False,
        connection_state: str = "connected",
    ) -> CredentialRecord:
        """Update only the short-lived session payload (e.g. after auto-renew)."""
        return self.save_credentials(
            account_id,
            platform,
            session_payload=session_payload,
            connection_state=connection_state,
            bump_revision=bump_revision,
        )

    def set_connection_state(
        self,
        account_id: str,
        platform: str,
        connection_state: str,
        *,
        error_code: str | None = None,
        error_message: str | None = None,
        data_state: str | None = None,
    ) -> dict[str, Any]:
        """Update ``platform_sync_status.connection_state`` and error metadata."""
        state = self._validate_state(connection_state)
        now = now_utc_iso()
        patch: dict[str, Any] = {
            "connection_state": state,
            "error_code": error_code,
            "error_message": error_message,
        }
        if state == "connected":
            patch["connected_at"] = now
            patch["disconnected_at"] = None
            patch["error_code"] = None
            patch["error_message"] = None
        elif state == "disconnected":
            patch["disconnected_at"] = now
        if data_state is not None:
            patch["data_state"] = data_state
        return self._repo.upsert_sync_status(account_id, platform, patch)

    def mark_needs_reauth(
        self,
        account_id: str,
        platform: str,
        *,
        error_code: str = "needs_reauth",
        error_message: str = "登录状态已失效，请重新认证",
    ) -> dict[str, Any]:
        """Transition platform to ``needs_reauth`` so background polling stops and banner shows."""
        return self.set_connection_state(
            account_id,
            platform,
            "needs_reauth",
            error_code=error_code,
            error_message=error_message,
        )

    def disconnect(
        self,
        account_id: str,
        platform: str,
        *,
        clear_secret: bool = True,
        clear_session: bool = True,
    ) -> CredentialRecord:
        """Disconnect a platform, bump connection_revision, and optionally wipe secrets."""
        return self.save_credentials(
            account_id,
            platform,
            auto_renew=False if clear_secret else None,
            connection_state="disconnected",
            bump_revision=True,
            clear_secret=clear_secret,
            clear_session=clear_session,
        )

    def list_reauth_platforms(self, account_id: str) -> list[dict[str, Any]]:
        """Return all platforms currently in ``needs_reauth`` for an account."""
        conn = db.get_connection(self._data_dir)
        rows = conn.execute(
            """
            SELECT platform, error_code, error_message, last_attempt_at
            FROM platform_sync_status
            WHERE account_id = ? AND connection_state = 'needs_reauth'
            ORDER BY platform ASC
            """,
            (account_id,),
        ).fetchall()
        return [
            {
                "platform": r["platform"],
                "error_code": r["error_code"],
                "error_message": r["error_message"],
                "last_attempt_at": r["last_attempt_at"],
            }
            for r in rows
        ]

    def run_with_reauth(
        self,
        account_id: str,
        platform: str,
        operation: Callable[[CredentialRecord], T],
        *,
        renew_fn: Callable[[dict[str, Any], CredentialRecord], dict[str, Any]] | None = None,
    ) -> T:
        """Execute a synchronous platform operation with automatic 1x reauth retry.

        On ``AuthExpiredError``:
        - If ``record.auto_renew`` is True, ``record.secret_payload`` is present,
          and ``renew_fn`` is provided: call ``renew_fn(secret_payload, record)``,
          persist the refreshed ``session_payload``, and retry ``operation`` once.
        - Otherwise (or if renewal/retry fails): mark ``connection_state='needs_reauth'``
          and raise ``ReauthRequiredError``.
        """
        record = self.get(account_id, platform)
        try:
            return operation(record)
        except ReauthRequiredError as exc:
            self.mark_needs_reauth(account_id, platform, error_code=exc.code, error_message=str(exc))
            raise
        except AuthExpiredError as exc:
            if not (record.can_auto_renew and renew_fn is not None):
                self.mark_needs_reauth(account_id, platform, error_code=exc.code, error_message=str(exc))
                raise ReauthRequiredError(str(exc), code=exc.code) from exc

            try:
                new_session = renew_fn(record.secret_payload, record)  # type: ignore[arg-type]
                if not isinstance(new_session, dict) or not new_session:
                    raise ReauthRequiredError("自动续期未返回有效会话", code="renew_empty")
            except (AuthExpiredError, ReauthRequiredError) as renew_exc:
                self.mark_needs_reauth(
                    account_id,
                    platform,
                    error_code=renew_exc.code,
                    error_message=str(renew_exc),
                )
                raise ReauthRequiredError(str(renew_exc), code=renew_exc.code) from renew_exc

            updated_record = self.update_session(
                account_id,
                platform,
                new_session,
                bump_revision=False,
                connection_state="connected",
            )
            try:
                return operation(updated_record)
            except (AuthExpiredError, ReauthRequiredError) as retry_exc:
                self.mark_needs_reauth(
                    account_id,
                    platform,
                    error_code=retry_exc.code,
                    error_message=str(retry_exc),
                )
                raise ReauthRequiredError(str(retry_exc), code=retry_exc.code) from retry_exc

    async def run_with_reauth_async(
        self,
        account_id: str,
        platform: str,
        operation: Callable[[CredentialRecord], Awaitable[T]],
        *,
        renew_fn: Callable[[dict[str, Any], CredentialRecord], Awaitable[dict[str, Any]] | dict[str, Any]] | None = None,
    ) -> T:
        """Async version of ``run_with_reauth`` for ``sync_worker`` and async adapters."""
        record = self.get(account_id, platform)
        try:
            return await operation(record)
        except ReauthRequiredError as exc:
            self.mark_needs_reauth(account_id, platform, error_code=exc.code, error_message=str(exc))
            raise
        except AuthExpiredError as exc:
            if not (record.can_auto_renew and renew_fn is not None):
                self.mark_needs_reauth(account_id, platform, error_code=exc.code, error_message=str(exc))
                raise ReauthRequiredError(str(exc), code=exc.code) from exc

            try:
                maybe_session = renew_fn(record.secret_payload, record)  # type: ignore[arg-type]
                new_session = await maybe_session if inspect.isawaitable(maybe_session) else maybe_session
                if not isinstance(new_session, dict) or not new_session:
                    raise ReauthRequiredError("自动续期未返回有效会话", code="renew_empty")
            except (AuthExpiredError, ReauthRequiredError) as renew_exc:
                self.mark_needs_reauth(
                    account_id,
                    platform,
                    error_code=renew_exc.code,
                    error_message=str(renew_exc),
                )
                raise ReauthRequiredError(str(renew_exc), code=renew_exc.code) from renew_exc

            updated_record = self.update_session(
                account_id,
                platform,
                new_session,
                bump_revision=False,
                connection_state="connected",
            )
            try:
                return await operation(updated_record)
            except (AuthExpiredError, ReauthRequiredError) as retry_exc:
                self.mark_needs_reauth(
                    account_id,
                    platform,
                    error_code=retry_exc.code,
                    error_message=str(retry_exc),
                )
                raise ReauthRequiredError(str(retry_exc), code=retry_exc.code) from retry_exc


def run_with_reauth(
    account_id: str,
    platform: str,
    operation: Callable[[CredentialRecord], T],
    *,
    renew_fn: Callable[[dict[str, Any], CredentialRecord], dict[str, Any]] | None = None,
    vault: CredentialVault | None = None,
    data_dir: Path | str | None = None,
) -> T:
    """Module-level helper for synchronous ``CredentialVault.run_with_reauth``."""
    v = vault or CredentialVault(data_dir)
    return v.run_with_reauth(account_id, platform, operation, renew_fn=renew_fn)


async def run_with_reauth_async(
    account_id: str,
    platform: str,
    operation: Callable[[CredentialRecord], Awaitable[T]],
    *,
    renew_fn: Callable[[dict[str, Any], CredentialRecord], Awaitable[dict[str, Any]] | dict[str, Any]] | None = None,
    vault: CredentialVault | None = None,
    data_dir: Path | str | None = None,
) -> T:
    """Module-level helper for asynchronous ``CredentialVault.run_with_reauth_async``."""
    v = vault or CredentialVault(data_dir)
    return await v.run_with_reauth_async(account_id, platform, operation, renew_fn=renew_fn)
