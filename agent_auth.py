"""Agent authentication, token management, hash indexing and scoped permissions."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

import auth
import tx_wal
from storage import JsonFileCorruptionError, locked_json_update, read_json_file
from user_paths import DATA_DIR, user_dir

logger = logging.getLogger(__name__)

CST = timezone(timedelta(hours=8))
TOKEN_PREFIX = "cda_"
LAST_USED_THROTTLE_SECONDS = 300  # Only update last_used_at once per 5 minutes per token
VALID_SCOPES = frozenset({"read", "academic_write", "write", "delete"})
DEFAULT_NEW_TOKEN_SCOPES = ["read"]
V2_TIER_SCOPES = {
    "read": ["read"],
    "academic_collaborate": ["read", "academic_write"],
    "full_collaborate": ["read", "academic_write", "write"],
}
V2_MODE_ALIASES = {
    "read": "read",
    "collaborate": "academic_collaborate",
    "academic_collaborate": "academic_collaborate",
    "full_collaborate": "full_collaborate",
}


def resolve_v2_tier(scopes: list[str] | set[str] | tuple[str, ...] | None, tier: str | None = None) -> str:
    """Resolve a v2 token's effective tier without silently escalating legacy tokens."""
    if isinstance(tier, str):
        cleaned = tier.strip()
        if cleaned in V2_MODE_ALIASES:
            return V2_MODE_ALIASES[cleaned]
    scope_set = set(scopes or ())
    if "academic_write" in scope_set and "write" in scope_set:
        return "full_collaborate"
    if "academic_write" in scope_set or "write" in scope_set:
        return "academic_collaborate"
    return "read"


def _token_file(username: str) -> Path:
    return user_dir(username) / "agent_token.json"


def _index_file() -> Path:
    return DATA_DIR / "agent_token_index.json"


def _pending_wal_dir() -> Path:
    return DATA_DIR / ".token_wal_pending"


def _pending_wal_marker(username: str) -> Path:
    return _pending_wal_dir() / username


def _mark_pending_token_wal(username: str, u_dir: Path) -> None:
    pending_dir = _pending_wal_dir()
    pending_dir.mkdir(parents=True, exist_ok=True)
    _pending_wal_marker(username).write_text(str(u_dir), encoding="utf-8")


def _clear_pending_token_wal(username: str) -> None:
    try:
        _pending_wal_marker(username).unlink(missing_ok=True)
    except OSError:
        pass


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _normalize_tokens_data(data: dict | list, username: str) -> dict:
    """Normalize legacy single-token dict or multi-token format into a unified structure."""
    if not isinstance(data, dict):
        return {"tokens": []}

    tokens = list(data.get("tokens", [])) if isinstance(data.get("tokens"), list) else []

    # Check for legacy single-token format at top level
    legacy_hash = data.get("token_hash")
    if legacy_hash and isinstance(legacy_hash, str) and not any(t.get("token_hash") == legacy_hash for t in tokens):
        tokens.insert(0, {
            "id": "legacy",
            "name": "默认凭据 (Legacy)",
            "token_hash": legacy_hash,
            "account_id": data.get("account_id"),
            "created_at": data.get("created_at"),
            "expires_at": None,
            "scopes": ["read", "write", "delete"],
            "last_used_at": data.get("last_used_at"),
            "revoked": False,
        })

    return {
        "tokens": tokens,
        "v2_cutover": bool(data.get("v2_cutover")),
        # Preserve top-level fields for backward compatibility if active tokens exist
        "token_hash": tokens[0]["token_hash"] if tokens and not tokens[0].get("revoked") else None,
        "account_id": tokens[0].get("account_id") if tokens else None,
        "created_at": tokens[0].get("created_at") if tokens else None,
        "last_used_at": tokens[0].get("last_used_at") if tokens else None,
    }


def _update_index_add(
    token_hash: str,
    username: str,
    token_id: str,
    account_id: str | None,
    *,
    index_path: Path | None = None,
) -> None:
    """Add a token mapping to the global hash index (fail-closed on corrupt index)."""
    target = index_path or _index_file()

    def mutate(index):
        if index is not None and not isinstance(index, dict):
            raise JsonFileCorruptionError(target)
        out = dict(index) if isinstance(index, dict) else {}
        out[token_hash] = {
            "username": username,
            "token_id": token_id,
            "account_id": account_id,
        }
        return out

    locked_json_update(target, {}, mutate)


def _update_index_remove(token_hashes: list[str], *, index_path: Path | None = None) -> None:
    """Remove token mappings from the global hash index (fail-closed on corrupt index)."""
    if not token_hashes:
        return
    target = index_path or _index_file()

    def mutate(index):
        if index is not None and not isinstance(index, dict):
            raise JsonFileCorruptionError(target)
        out = dict(index) if isinstance(index, dict) else {}
        for h in token_hashes:
            out.pop(h, None)
        return out

    locked_json_update(target, {}, mutate)


def rebuild_token_index() -> None:
    """Reconstruct the global token hash index by scanning all user token files."""
    users_dir = DATA_DIR / "users"
    new_index = {}
    for user_path in users_dir.iterdir() if users_dir.exists() else []:
        if not user_path.is_dir():
            continue
        token_path = user_path / "agent_token.json"
        if not token_path.exists():
            continue
        try:
            raw_data = read_json_file(token_path, {})
            normalized = _normalize_tokens_data(raw_data, user_path.name)
            for tok in normalized.get("tokens", []):
                th = tok.get("token_hash")
                if th and not tok.get("revoked"):
                    new_index[th] = {
                        "username": user_path.name,
                        "token_id": tok.get("id"),
                        "account_id": tok.get("account_id"),
                    }
        except Exception:
            continue

    def replace_all(_data):
        return new_index

    locked_json_update(_index_file(), {}, replace_all)


def create_token(
    username: str,
    name: str = "",
    scopes: list[str] | None = None,
    expires_in_days: int | None = None,
    *,
    protocol: int = 1,
    tier: str | None = None,
) -> str:
    """Generate a new high-entropy Agent API token with specific scopes and optional expiration."""
    return _create_token(username, name, scopes, expires_in_days, protocol, tier=tier)


def _create_token(username, name, scopes, expires_in_days, protocol, *, tier=None):
    u_dir = user_dir(username)

    def plan():
        account = auth.account_metadata(username)
        if not account or account.get("status") != "active":
            raise ValueError("account is not active")

        raw_token = f"{TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
        thash = _token_hash(raw_token)
        now = datetime.now(CST)
        now_iso = now.isoformat()
        account_id = account.get("account_id")

        # Newly issued tokens default to read-only; only legacy records keep full scopes.
        valid_scopes = []
        if scopes is not None:
            for s in scopes:
                s_clean = str(s).strip().lower()
                if s_clean in VALID_SCOPES and s_clean not in valid_scopes:
                    valid_scopes.append(s_clean)
            if not valid_scopes:
                valid_scopes = ["read"]
        else:
            valid_scopes = list(DEFAULT_NEW_TOKEN_SCOPES)

        expires_at = None
        if expires_in_days is not None and isinstance(expires_in_days, int):
            expires_at = (now + timedelta(days=expires_in_days)).isoformat()

        extra_v2 = {}
        if protocol == 2:
            if tier is not None:
                resolved_tier = V2_MODE_ALIASES.get(str(tier).strip())
                if not resolved_tier:
                    raise ValueError("无效的连接权限档位")
            else:
                resolved_tier = resolve_v2_tier(valid_scopes)
            valid_scopes = list(V2_TIER_SCOPES[resolved_tier])
            extra_v2 = {"protocol": 2, "tier": resolved_tier, "verified_at": None}

        token_file = u_dir / "agent_token.json"
        existing_raw = read_json_file(token_file, {})
        normalized = _normalize_tokens_data(existing_raw, username)
        tokens = normalized.get("tokens", [])
        if sum(
            not t.get("revoked") and (not t.get("expires_at") or str(t["expires_at"]) > now_iso)
            for t in tokens
        ) >= 20:
            raise ValueError("有效 Agent Token 最多 20 个，请先撤销不用的凭据")

        token_id = f"cda_tok_{secrets.token_hex(6)}"
        token_entry = {
            "id": token_id,
            "name": (name or "").strip() or ("学习连接" if protocol == 2 else "Agent Token"),
            "token_hash": thash,
            "account_id": account_id,
            "created_at": now_iso,
            "expires_at": expires_at,
            "scopes": valid_scopes,
            **extra_v2,
            "last_used_at": None,
            "revoked": False,
        }
        # Never persist raw_token in WAL; only hashed token_entry is written to disk.
        _mark_pending_token_wal(username, u_dir)
        return tx_wal.TxPlan(
            payload={
                "action": "create",
                "token_entry": token_entry,
                "add_index": {
                    thash: {
                        "username": username,
                        "token_id": token_id,
                        "account_id": account_id,
                    }
                },
                "remove_hashes": [],
            },
            result=raw_token,
        )

    try:
        return tx_wal.execute_tx(
            username,
            "agent_token_index_sync",
            plan_fn=plan,
            data_dir=DATA_DIR,
            base_dir=u_dir,
        )
    finally:
        if not (u_dir / tx_wal.WAL_FILENAME).exists():
            _clear_pending_token_wal(username)


def verify_v2_token(username, token_id):
    """Mark a v2 token as verified on its first successful read without revoking other connections."""
    verified = False

    def verify(data):
        nonlocal verified
        normalized = _normalize_tokens_data(data, username)
        tokens = normalized["tokens"]
        candidate = next((item for item in tokens if item["id"] == token_id
                          and item.get("protocol") == 2 and not item.get("revoked")), None)
        if candidate is None:
            return normalized
        verified = True
        if candidate.get("verified_at"):
            return normalized
        candidate["verified_at"] = datetime.now(CST).isoformat()
        return _normalize_tokens_data(normalized, username)

    with auth.account_operation(username, data_dir=DATA_DIR):
        locked_json_update(_token_file(username), {}, verify)
    return verified


def revoke_token(username: str, token_id: str | None = None) -> bool:
    """Revoke one specific token (by token_id) or all tokens if token_id is None."""
    u_dir = user_dir(username)

    def plan():
        token_file = u_dir / "agent_token.json"
        raw_data = read_json_file(token_file, {})
        normalized = _normalize_tokens_data(raw_data, username)
        revoke_ids = []
        removed_hashes = []
        for tok in normalized.get("tokens", []):
            if tok.get("revoked"):
                continue
            if token_id is None or tok.get("id") == token_id:
                if tok.get("id") is not None:
                    revoke_ids.append(tok["id"])
                if tok.get("token_hash"):
                    removed_hashes.append(tok["token_hash"])
        if not revoke_ids and not removed_hashes:
            return tx_wal.TxPlan(payload={}, skip=True, result=False)
        _mark_pending_token_wal(username, u_dir)
        return tx_wal.TxPlan(
            payload={
                "action": "revoke",
                "revoke_ids": revoke_ids,
                "remove_hashes": removed_hashes,
            },
            result=True,
        )

    try:
        return bool(
            tx_wal.execute_tx(
                username,
                "agent_token_index_sync",
                plan_fn=plan,
                data_dir=DATA_DIR,
                base_dir=u_dir,
            )
        )
    finally:
        if not (u_dir / tx_wal.WAL_FILENAME).exists():
            _clear_pending_token_wal(username)


def get_token_info(username: str) -> dict:
    """Get metadata about the user's active agent tokens without exposing the token hash."""
    raw_data = read_json_file(_token_file(username), {})
    normalized = _normalize_tokens_data(raw_data, username)
    now = datetime.now(CST)

    tokens_list = []
    for t in normalized.get("tokens", []):
        if t.get("revoked"):
            continue
        is_expired = False
        if t.get("expires_at"):
            try:
                exp_dt = datetime.fromisoformat(t["expires_at"])
                if exp_dt.tzinfo is None:
                    exp_dt = exp_dt.replace(tzinfo=CST)
                is_expired = exp_dt < now
            except (TypeError, ValueError):
                is_expired = True

        proto = t.get("protocol", 1)
        raw_scopes = t.get("scopes", ["read"])
        resolved_tier = resolve_v2_tier(raw_scopes, t.get("tier")) if proto == 2 else None
        effective_scopes = list(V2_TIER_SCOPES[resolved_tier]) if proto == 2 else raw_scopes
        entry = {
            "id": t.get("id"),
            "name": t.get("name", "Agent Token"),
            "protocol": proto,
            "verified_at": t.get("verified_at"),
            "created_at": t.get("created_at"),
            "expires_at": t.get("expires_at"),
            "is_expired": is_expired,
            "scopes": effective_scopes,
            "last_used_at": t.get("last_used_at"),
        }
        if proto == 2:
            entry["tier"] = resolved_tier
        tokens_list.append(entry)

    has_active = any(not t["is_expired"] for t in tokens_list)
    first_active = next((t for t in tokens_list if not t["is_expired"]), None)
    return {
        "has_token": has_active,
        "v2_cutover": normalized["v2_cutover"],
        "created_at": first_active["created_at"] if first_active else None,
        "last_used_at": first_active["last_used_at"] if first_active else None,
        "tokens": tokens_list,
    }


def resolve_token(token: str) -> dict | None:
    """Resolve a raw token via the global hash index, validating expiration, account status, and scopes."""
    if not token or not isinstance(token, str):
        return None
    token = token.strip()
    if not token.startswith(TOKEN_PREFIX):
        return None

    computed_hash = _token_hash(token)
    index_file = _index_file()

    # Look up in index
    entry = None
    if index_file.exists():
        index_data = read_json_file(index_file, {})
        entry = index_data.get(computed_hash)

    # If a token creation crashed between agent_token.json and agent_token_index.json,
    # recover any pending per-user WAL before treating the token as missing.
    if not entry and index_file.exists():
        if _recover_pending_token_wals():
            index_data = read_json_file(index_file, {})
            entry = index_data.get(computed_hash)

    # Invalid tokens must not cause an all-user scan on every request.
    if not index_file.exists():
        _recover_pending_token_wals(scan_all=True)
        if not index_file.exists():
            rebuild_token_index()
        index_data = read_json_file(index_file, {})
        entry = index_data.get(computed_hash)

    if not entry or not isinstance(entry, dict):
        return None

    username = entry.get("username")
    token_id = entry.get("token_id")
    if not username:
        return None

    # Check account status
    account = auth.account_metadata(username)
    if not account or account.get("status") != "active":
        return None
    if entry.get("account_id") and account.get("account_id") and account.get("account_id") != entry.get("account_id"):
        return None



    # Read user's token file to verify specific token record
    token_file = _token_file(username)
    if not token_file.exists():
        return None

    wal_recovered = tx_wal.ensure_recovered(
        username,
        data_dir=DATA_DIR,
        base_dir=token_file.parent,
        suppress_ledger_error=True,
    )
    if wal_recovered:
        raw_data = read_json_file(token_file, {})
    else:
        with tx_wal.skip_wal_recovery(token_file.parent):
            raw_data = read_json_file(token_file, {})
    normalized = _normalize_tokens_data(raw_data, username)
    matched_tok = None
    for tok in normalized.get("tokens", []):
        if tok.get("revoked"):
            continue
        if tok.get("token_hash") and hmac.compare_digest(tok["token_hash"], computed_hash):
            matched_tok = tok
            break

    if not matched_tok:
        return None

    now = datetime.now(CST)

    # Check expiration
    if matched_tok.get("expires_at"):
        try:
            exp_dt = datetime.fromisoformat(matched_tok["expires_at"])
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=CST)
            if exp_dt < now:
                return None  # Expired
        except (TypeError, ValueError):
            return None

    # Throttle last_used_at update: only write if > LAST_USED_THROTTLE_SECONDS since last record
    last_used_raw = matched_tok.get("last_used_at")
    should_touch = False
    if not last_used_raw:
        should_touch = True
    else:
        try:
            prev_dt = datetime.fromisoformat(last_used_raw)
            if prev_dt.tzinfo is None:
                prev_dt = prev_dt.replace(tzinfo=CST)
            if (now - prev_dt).total_seconds() >= LAST_USED_THROTTLE_SECONDS:
                should_touch = True
        except (TypeError, ValueError):
            should_touch = True

    if should_touch and wal_recovered:
        now_iso = now.isoformat()

        def touch(data):
            norm = _normalize_tokens_data(data, username)
            for t in norm.get("tokens", []):
                if t.get("token_hash") and hmac.compare_digest(t["token_hash"], computed_hash):
                    t["last_used_at"] = now_iso
                    break
            norm["last_used_at"] = now_iso
            return norm

        with auth.account_operation(username, data_dir=DATA_DIR):
            current = auth.account_metadata(username)
            if not current or current.get("status") != "active" or current.get("account_id") != account.get("account_id"):
                return None
            locked_json_update(token_file, {}, touch)

    proto = matched_tok.get("protocol", 1)
    raw_scopes = matched_tok.get("scopes", ["read"])
    resolved_tier = resolve_v2_tier(raw_scopes, matched_tok.get("tier")) if proto == 2 else None
    effective_scopes = list(V2_TIER_SCOPES[resolved_tier]) if proto == 2 else list(raw_scopes)

    return {
        "username": username,
        "token_id": matched_tok.get("id", token_id),
        "protocol": proto,
        "tier": resolved_tier,
        "verified_at": matched_tok.get("verified_at"),
        "account_identity": (account["account_id"], account["session_version"]),
        "name": matched_tok.get("name", "Agent Token"),
        "scopes": effective_scopes,
        "token_hash_prefix": computed_hash[:16],
    }


def username_for_token(token: str) -> str | None:
    """Backward-compatible helper returning username for a valid token."""
    res = resolve_token(token)
    return res["username"] if res else None


def _recover_pending_token_wals(*, scan_all: bool = False) -> bool:
    """Recover pending `agent_token_index_sync` WALs without scanning all users in steady state.

    Per-user errors (including another user's corrupt WAL) are isolated and logged so
    one broken account can never block authentication or recovery for unrelated users.
    """
    candidates: list[tuple[str, Path, Path | None]] = []
    if scan_all:
        users_dir = DATA_DIR / "users"
        if not users_dir.exists():
            return False
        for user_path in users_dir.iterdir():
            if not user_path.is_dir():
                continue
            if (user_path / tx_wal.WAL_FILENAME).exists():
                candidates.append((user_path.name, user_path, _pending_wal_marker(user_path.name)))
    else:
        pending_dir = _pending_wal_dir()
        if not pending_dir.exists():
            return False
        for marker_path in pending_dir.iterdir():
            if not marker_path.is_file():
                continue
            uname = marker_path.name
            user_path = DATA_DIR / "users" / uname
            try:
                recorded = marker_path.read_text(encoding="utf-8").strip()
                if recorded:
                    rec_path = Path(recorded)
                    if rec_path.is_dir():
                        user_path = rec_path
            except OSError:
                pass
            candidates.append((uname, user_path, marker_path))

    recovered_any = False
    for uname, user_path, marker_path in candidates:
        wal_file = user_path / tx_wal.WAL_FILENAME
        if not wal_file.exists():
            if marker_path is not None:
                try:
                    marker_path.unlink(missing_ok=True)
                except OSError:
                    pass
            continue
        try:
            raw = json.loads(wal_file.read_bytes())
        except Exception as exc:
            logger.warning("Skipping unreadable WAL during token index recovery for %s: %s", uname, exc)
            continue
        if not isinstance(raw, dict):
            logger.warning("Skipping invalid WAL shape during token index recovery for %s", uname)
            continue
        if raw.get("op_type") != "agent_token_index_sync":
            if marker_path is not None:
                try:
                    marker_path.unlink(missing_ok=True)
                except OSError:
                    pass
            continue
        try:
            tx_wal.ensure_recovered(
                uname,
                data_dir=DATA_DIR,
                base_dir=user_path,
                suppress_ledger_error=True,
            )
            if not wal_file.exists():
                recovered_any = True
                if marker_path is not None:
                    try:
                        marker_path.unlink(missing_ok=True)
                    except OSError:
                        pass
        except Exception as exc:
            logger.warning("Isolated token WAL recovery failure for %s: %s", uname, exc)
            continue
    return recovered_any


def _wal_apply_token_primary(ctx: tx_wal.TxContext) -> None:
    payload = ctx.payload
    action = payload["action"]
    token_file = ctx.user_dir / "agent_token.json"

    if action == "create":
        entry = dict(payload["token_entry"])

        def add_token(data):
            if data is not None and not isinstance(data, dict):
                raise JsonFileCorruptionError(token_file)
            normalized = _normalize_tokens_data(data or {}, ctx.username)
            tokens = normalized.get("tokens", [])
            if any(
                t.get("id") == entry.get("id") or t.get("token_hash") == entry.get("token_hash")
                for t in tokens
            ):
                return normalized
            tokens.insert(0, entry)
            tokens = [t for t in tokens if not t.get("revoked")] + [t for t in tokens if t.get("revoked")][:100]
            active_tokens = [t for t in tokens if not t.get("revoked")]
            normalized["tokens"] = tokens
            normalized["token_hash"] = active_tokens[0]["token_hash"] if active_tokens else None
            normalized["account_id"] = active_tokens[0].get("account_id") if active_tokens else None
            normalized["created_at"] = active_tokens[0].get("created_at") if active_tokens else None
            normalized["last_used_at"] = active_tokens[0].get("last_used_at") if active_tokens else None
            return normalized

        locked_json_update(token_file, {}, add_token)
        return

    if action == "revoke":
        revoke_ids = set(payload.get("revoke_ids") or [])
        remove_hashes = set(payload.get("remove_hashes") or [])

        def remove_tokens(data):
            if data is not None and not isinstance(data, dict):
                raise JsonFileCorruptionError(token_file)
            normalized = _normalize_tokens_data(data or {}, ctx.username)
            tokens = normalized.get("tokens", [])
            for tok in tokens:
                if tok.get("revoked"):
                    continue
                if tok.get("id") in revoke_ids or tok.get("token_hash") in remove_hashes:
                    tok["revoked"] = True
            active_tokens = [t for t in tokens if not t.get("revoked")]
            normalized["tokens"] = tokens
            normalized["token_hash"] = active_tokens[0]["token_hash"] if active_tokens else None
            normalized["account_id"] = active_tokens[0].get("account_id") if active_tokens else None
            normalized["created_at"] = active_tokens[0].get("created_at") if active_tokens else None
            normalized["last_used_at"] = active_tokens[0].get("last_used_at") if active_tokens else None
            return normalized

        locked_json_update(token_file, {}, remove_tokens)
        return

    raise ValueError(f"Unsupported agent_token_index_sync action: {action}")


def _wal_is_token_primary_applied(ctx: tx_wal.TxContext) -> bool:
    payload = ctx.payload
    action = payload["action"]
    token_file = ctx.user_dir / "agent_token.json"
    if not token_file.exists():
        return False
    raw = read_json_file(token_file, {})
    if not isinstance(raw, dict):
        raise JsonFileCorruptionError(token_file)
    normalized = _normalize_tokens_data(raw, ctx.username)
    tokens = normalized.get("tokens", [])
    if action == "create":
        entry = payload["token_entry"]
        return any(
            t.get("id") == entry.get("id") or t.get("token_hash") == entry.get("token_hash")
            for t in tokens
        )
    if action == "revoke":
        revoke_ids = set(payload.get("revoke_ids") or [])
        remove_hashes = set(payload.get("remove_hashes") or [])
        return not any(
            not t.get("revoked") and (t.get("id") in revoke_ids or t.get("token_hash") in remove_hashes)
            for t in tokens
        )
    return False


def _wal_apply_token_index_secondary(ctx: tx_wal.TxContext) -> None:
    payload = ctx.payload
    index_path = ctx.data_dir / "agent_token_index.json"
    remove_hashes = list(payload.get("remove_hashes") or [])
    if remove_hashes:
        _update_index_remove(remove_hashes, index_path=index_path)

    add_index = payload.get("add_index") or {}
    if add_index:
        # Guard against re-adding a token that was subsequently revoked.
        token_file = ctx.user_dir / "agent_token.json"
        active_hashes = None
        if token_file.exists():
            raw = read_json_file(token_file, {})
            if isinstance(raw, dict):
                norm = _normalize_tokens_data(raw, ctx.username)
                active_hashes = {
                    t.get("token_hash") for t in norm.get("tokens", []) if not t.get("revoked") and t.get("token_hash")
                }
        for thash, meta in add_index.items():
            if active_hashes is not None and thash not in active_hashes:
                continue
            _update_index_add(
                thash,
                meta["username"],
                meta["token_id"],
                meta.get("account_id"),
                index_path=index_path,
            )


tx_wal.register_handler(
    "agent_token_index_sync",
    tx_wal.TxHandler(
        apply_primary=_wal_apply_token_primary,
        apply_secondary=_wal_apply_token_index_secondary,
        is_primary_applied=_wal_is_token_primary_applied,
    ),
)
