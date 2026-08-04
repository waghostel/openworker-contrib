"""Codex OAuth — PKCE login/refresh/logout for OpenAI Codex/ChatGPT models.

The Codex provider needs user-level OAuth tokens rather than an API key. This module
owns the login flow, credential storage (under ``provider:openai-codex``), and refresh.

Design is deliberately parallel to the OpenWorker Cloud PKCE flow (``cloud.py``) but
independent — Cloud sign-in and Codex OAuth are separate concerns with separate tokens,
so they never share a profile or state space.
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import json
import logging
import os
from pathlib import Path
import secrets as _secrets
import threading
import time
import urllib.parse
from typing import Any, Optional

import httpx

from ..secrets import SecretStore
from .codex_config import (
    CODEX_AUDIENCE,
    CODEX_AUTH_DOMAIN,
    CODEX_AUTHORIZE_URL,
    CODEX_CLIENT_ID,
    CODEX_SCOPES,
    CODEX_TOKEN_URL,
)

logger = logging.getLogger("coworker.codex_auth")

CODEX_PROFILE = "provider:openai-codex"
_TRANSPORT_ERROR_CATEGORIES = frozenset(
    {
        "invalid_token",
        "entitlement",
        "quota",
        "unsupported_feature",
        "incomplete",
        "upstream",
    }
)

# Pending PKCE verifiers keyed by OAuth state; in-process only.
_pending_lock = threading.Lock()
_pending_logins: dict[str, dict[str, Any]] = {}
_PENDING_TTL = 600
_TOKEN_EXCHANGE_TIMEOUT = 15
_REFRESH_TIMEOUT = 15
# Lifecycle operations may need to wait for the refresh transaction, which holds
# the store lock across the bounded HTTP request.
_REFRESH_WAIT_TIMEOUT = _REFRESH_TIMEOUT + 10
_LIFECYCLE_STORE_TIMEOUT = _REFRESH_TIMEOUT + 10
_CLOCK_SKEW_SECONDS = 60


def _safe_float(val: Any, default: float = 0.0) -> float:
    """Convert *val* to float, returning *default* on failure.

    This guards against non-numeric values stored in SecretStore profiles
    (e.g. from manual edits or legacy versions) that would otherwise cause
    a hard crash when computing token expiry.
    """
    if val is None:
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


# OAuth endpoints — imported from codex_config so a backend change is one edit.

# Per-profile-key single-flight refresh state so multiple accounts never collide.
# Each entry owns its own Condition; keyed by profile key (e.g. "provider:openai-codex").
class _RefreshState:
    def __init__(self) -> None:
        self.cond = threading.Condition()
        self.refreshing = False
        self.result: Optional[str] = None
        self.completed: bool = False
        self.timestamp: float = 0.0
        self.generation: int = 0
        # Login operations are ordered independently from refresh work.  The
        # latest operation is the only one allowed to commit its exchange.
        self.login_operation_counter: int = 0
        self.active_login_operation: Optional[int] = None
        # A failed lifecycle write must make persisted credentials unusable
        # until a later login or refresh commits successfully.
        self.invalidated: bool = False
        self.refresh_allowed: bool = True
        # Note: no per-instance lock — state.cond serves as the synchronizer.

_refresh_states: dict[str, _RefreshState] = {}
_refresh_states_lock = threading.Lock()

# Lock-order rule: when both _refresh_states_lock and state.cond are required,
# always acquire _refresh_states_lock first, then state.cond. This order prevents
# deadlocks between logout, clear_token, complete_login, and _refresh.

# Completed states use a freshness threshold so callers can reuse a cached
# result instead of triggering a duplicate refresh.
_REFRESH_STATE_TTL = 60.0


def _get_refresh_state(profile_key: str) -> _RefreshState:
    """Get or create a per-profile refresh state.

    States persist for the lifetime of the process.  Cleanup is unnecessary
    because there is at most one state per profile key, and the number of
    profiles is bounded by the number of configured accounts (typically 1).
    """
    with _refresh_states_lock:
        if profile_key not in _refresh_states:
            _refresh_states[profile_key] = _RefreshState()
        state = _refresh_states[profile_key]
        with state.cond:
            _scrub_completed_state_locked(state)
        return state


def _canonical_profile_key(secrets: SecretStore) -> str:
    """Return the stable refresh-state identity for a SecretStore profile."""
    path = Path(secrets.path).expanduser().resolve(strict=False)
    return f"{os.path.normcase(str(path))}:{CODEX_PROFILE}"


def _advance_generation(state: _RefreshState) -> None:
    """Advance and scrub a profile generation while holding ``state.cond``."""
    state.generation += 1
    state.completed = False
    state.result = None
    state.timestamp = 0.0


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _now() -> float:
    return time.time()


def _scrub_completed_state_locked(state: _RefreshState) -> None:
    """Drop a stale cached result while retaining the stable state object."""
    if state.completed and _now() - state.timestamp >= _REFRESH_STATE_TTL:
        state.completed = False
        state.result = None
        state.timestamp = 0.0


# --- login --------------------------------------------------------------------


def begin_login(*, redirect_uri: str) -> dict[str, Any]:
    """Start a PKCE login for Codex OAuth. Returns the authorize URL and state
    the caller must keep for the callback exchange.

    ``redirect_uri`` is the loopback URL (e.g. ``http://127.0.0.1:<port>/codex/callback``).
    """
    verifier = _b64url(_secrets.token_bytes(48))
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    state = _secrets.token_urlsafe(16)

    with _pending_lock:
        # Clean expired entries.
        for key in list(_pending_logins.keys()):
            if float(_pending_logins[key]["created"]) < _now() - _PENDING_TTL:
                _pending_logins.pop(key, None)
        # Cap size at 100 to prevent unbounded memory growth.
        if len(_pending_logins) >= 100:
            oldest = min(_pending_logins, key=lambda k: float(_pending_logins[k]["created"]))
            _pending_logins.pop(oldest, None)
        _pending_logins[state] = {
            "verifier": verifier,
            "created": _now(),
            "redirect_uri": redirect_uri,
        }

    authorize_url = (
        CODEX_AUTHORIZE_URL
        + "?"
        + urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": CODEX_CLIENT_ID,
                "redirect_uri": redirect_uri,
                "scope": CODEX_SCOPES,
                "audience": CODEX_AUDIENCE,
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
    )
    return {"authorize_url": authorize_url, "state": state}


def complete_login(
    secrets: SecretStore, code: str, state: str, *, redirect_uri: str
) -> dict[str, Any]:
    """Exchange the authorization code for tokens and store them.

    Guard: the pending entry is only consumed (popped) AFTER validation
    so an attacker cannot exhaust legitimate entries with a correct state
    but wrong redirect_uri.
    """
    with _pending_lock:
        pending = _pending_logins.get(state)
        if pending is None:
            return {"ok": False, "error": "unknown sign-in attempt"}
        if float(pending.get("created", 0)) < _now() - _PENDING_TTL:
            _pending_logins.pop(state, None)
            return {"ok": False, "error": "expired sign-in attempt"}
        # Verify redirect_uri match before consuming the entry.
        stored_redirect = pending.get("redirect_uri")
        if stored_redirect and stored_redirect != redirect_uri:
            return {"ok": False, "error": "redirect_uri mismatch"}
        # All checks pass — now pop the entry.
        pending = _pending_logins.pop(state)

    # Reserve the login before doing any network work.  This both establishes
    # last-initiated-login-wins ordering and invalidates an older refresh
    # generation without holding the condition across the token exchange.
    refresh_state = _get_refresh_state(_canonical_profile_key(secrets))
    with refresh_state.cond:
        refresh_state.login_operation_counter += 1
        login_operation = refresh_state.login_operation_counter
        refresh_state.active_login_operation = login_operation
        _advance_generation(refresh_state)
        login_generation = refresh_state.generation

    try:
        resp = httpx.post(
            CODEX_TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "client_id": CODEX_CLIENT_ID,
                "code": code,
                "code_verifier": pending["verifier"],
                "redirect_uri": redirect_uri,
            },
            timeout=_TOKEN_EXCHANGE_TIMEOUT,
        )
    except (httpx.TimeoutException, httpx.RequestError):
        with refresh_state.cond:
            if refresh_state.active_login_operation == login_operation:
                refresh_state.active_login_operation = None
        # Do not reflect exception text: custom transports can include secrets.
        return {"ok": False, "error": "token exchange request failed"}
    except Exception:
        with refresh_state.cond:
            if refresh_state.active_login_operation == login_operation:
                refresh_state.active_login_operation = None
        logger.warning("Codex token exchange request failed")
        return {"ok": False, "error": "token exchange request failed"}
    try:
        response_ok = resp.status_code == 200
    except Exception:
        with refresh_state.cond:
            if refresh_state.active_login_operation == login_operation:
                refresh_state.active_login_operation = None
        logger.warning("Codex token exchange response handling failed")
        return {"ok": False, "error": "token exchange failed"}
    if not response_ok:
        with refresh_state.cond:
            if refresh_state.active_login_operation == login_operation:
                refresh_state.active_login_operation = None
        return {"ok": False, "error": "token exchange failed"}
    try:
        token_data = resp.json()
    except Exception:
        with refresh_state.cond:
            if refresh_state.active_login_operation == login_operation:
                refresh_state.active_login_operation = None
        return {"ok": False, "error": "token exchange returned invalid JSON"}

    # The generation transition and token write are one session commit.  The
    # exchange above deliberately remains outside this lock, but an old
    # refresh cannot observe the new generation until the new profile is fully
    # stored.  A logout, clear-token transition, or later login changes the
    # reserved generation and therefore supersedes this operation.
    with refresh_state.cond:
        if (
            refresh_state.active_login_operation != login_operation
            or refresh_state.generation != login_generation
        ):
            if refresh_state.active_login_operation == login_operation:
                refresh_state.active_login_operation = None
            return {"ok": False, "error": "sign-in superseded"}

        # Reserve the commit generation, then release the condition before the
        # cross-process store transaction.  Holding both locks creates a cycle
        # with refresh finalization and lifecycle invalidation.
        _advance_generation(refresh_state)
        commit_generation = refresh_state.generation

    stored = False
    profile: dict[str, Any] = {}
    try:
        with secrets.transaction(timeout=_LIFECYCLE_STORE_TIMEOUT):
            stored = _store_tokens(secrets, token_data, reset_transport=True)
            profile = (secrets.get(CODEX_PROFILE) or {}) if stored else {}
    except Exception:
        logger.error("Codex token storage failed")

    superseded_identity: Optional[str] = None
    with refresh_state.cond:
        still_current = (
            refresh_state.active_login_operation == login_operation
            and refresh_state.generation == commit_generation
        )
        refresh_state.active_login_operation = None
        if not still_current:
            # Do not delete a newer login.  A token written by this operation
            # has a unique credential identity, so it can be scrubbed safely.
            superseded_identity = profile.get("credential_identity") if stored else None
        elif not stored:
            refresh_state.invalidated = True
            refresh_state.refresh_allowed = False
            return {"ok": False, "error": "Token exchange returned malformed response"}
        else:
            refresh_state.invalidated = False
            refresh_state.refresh_allowed = True
            return {"ok": True, "signed_in": True, "account": profile.get("account", "")}

    if superseded_identity:
        try:
            with secrets.transaction(timeout=_LIFECYCLE_STORE_TIMEOUT):
                current = secrets.get(CODEX_PROFILE) or {}
                if current.get("credential_identity") == superseded_identity:
                    secrets.delete(CODEX_PROFILE)
        except Exception:
            logger.error("Codex superseded login cleanup failed")
    return {"ok": False, "error": "sign-in superseded"}


def _store_tokens(
    secrets: SecretStore, token: Any, *, reset_transport: bool = False
) -> bool:
    """Store token data into the profile. Returns ``True`` if the access_token
    was written, ``False`` if the response lacked a valid access_token (existing
    profile is NOT overwritten in that case).

    Defensively handles malformed input: non-dict tokens, invalid ``expires_in``,
    missing ``refresh_token``, and unexpected exceptions all produce a ``False``
    return instead of propagating.
    """
    if not isinstance(token, dict):
        logger.warning("Codex token response was not an object")
        return False

    try:
        access_token_value = token.get("access_token")
        if not access_token_value or not isinstance(access_token_value, str):
            # Do NOT overwrite existing profile with a missing/invalid access_token.
            return False

        profile = secrets.get(CODEX_PROFILE) or {"type": "oauth", "enabled": True}
        profile["credential_revision"] = int(profile.get("credential_revision") or 0) + 1
        profile["credential_identity"] = _secrets.token_urlsafe(18)
        profile["access_token"] = access_token_value
        # A new login invalidates evidence tied to the previous credential.
        # Refresh-token rotation keeps the account/session evidence intact.
        if reset_transport:
            profile.pop("transport_verified", None)
            profile.pop("verified_model", None)
            profile.pop("verified_models", None)
            profile.pop("transport_verified_at", None)
            profile.pop("transport_verified_revision", None)
            profile.pop("transport_verified_identity", None)
        # Only store refresh_token if it is a non-empty string.
        refresh = token.get("refresh_token")
        if refresh and isinstance(refresh, str):
            profile["refresh_token"] = refresh
        # Safe-parse expires_in; default to 3600 on any failure or implausible value.
        try:
            expires_in = int(token.get("expires_in") or 3600)
        except (TypeError, ValueError):
            expires_in = 3600
        if expires_in < 60:
            logger.warning("Codex token response expiration was invalid; using default")
            expires_in = 3600
        profile["expires"] = _now() + expires_in - _CLOCK_SKEW_SECONDS
        # Best-effort display info from id_token (JWT payload).  An email/name is
        # only a display account; account_id is populated exclusively from an
        # explicit account_id/accountId field.
        id_token = token.get("id_token", "")
        claims: dict[str, Any] = {}
        if id_token and isinstance(id_token, str):
            try:
                payload = id_token.split(".")[1]
                padded = payload + "=" * (-len(payload) % 4)
                import json as _json
                claims = _json.loads(base64.urlsafe_b64decode(padded))
                profile["account"] = claims.get("email") or claims.get("name") or ""
            except Exception:
                pass
        explicit_account_id = token.get("account_id") or token.get("accountId")
        if not explicit_account_id:
            explicit_account_id = claims.get("account_id") or claims.get("accountId")
        auth_claims = claims.get("https://api.openai.com/auth")
        if isinstance(auth_claims, dict):
            if not explicit_account_id:
                explicit_account_id = auth_claims.get("chatgpt_account_id")
            plan_type = auth_claims.get("chatgpt_plan_type")
            if isinstance(plan_type, str) and plan_type.strip():
                profile["plan_type"] = plan_type.strip()
            user_id = auth_claims.get("chatgpt_user_id") or auth_claims.get("user_id")
            if isinstance(user_id, str) and user_id.strip():
                profile["user_id"] = user_id.strip()
        if isinstance(explicit_account_id, str) and explicit_account_id.strip():
            profile["account_id"] = explicit_account_id.strip()
        elif reset_transport:
            profile.pop("account_id", None)
        secrets.put(CODEX_PROFILE, profile)
        return True
    except Exception:
        logger.error("Codex token storage failed")
        return False


# --- access token resolver ----------------------------------------------------


def status(secrets: SecretStore) -> dict[str, Any]:
    """Public, non-secret status: signed_in, status, account, expired, expires_at.

    ``signed_in`` is a boolean kept for backward compatibility.  The ``status``
    string provides a richer view:

    * ``"signed_in"`` — valid access token present and not yet expired
    * ``"expired"`` — access token exists but is expired, refresh_token is
      present so a refresh is possible
    * ``"refresh_failed"`` — access token is expired and no refresh_token
      remains (previous refresh failed or was never provided)
    * ``"signed_out"`` — no access token stored at all

    ``expires_at`` is based on the raw stored expiry without clock-skew
    adjustment, matching the timestamp the profile actually carries.
    """
    state = _get_refresh_state(_canonical_profile_key(secrets))
    with state.cond:
        if state.invalidated:
            # A failed persistence transition may leave a profile on disk, but
            # it is not a usable session until a newer lifecycle commit wins.
            return {
                "signed_in": False,
                "status": "signed_out",
                "account": "",
                "expired": False,
                "expires_at": "",
            }
    profile = secrets.get(CODEX_PROFILE) or {}
    access_token = profile.get("access_token")
    refresh_token = profile.get("refresh_token")
    expires = _safe_float(profile.get("expires"))

    import datetime as _datetime
    expires_at = (
        _datetime.datetime.fromtimestamp(expires, tz=_datetime.timezone.utc).isoformat()
        if expires
        else ""
    )

    transport_verified = bool(profile.get("transport_verified"))
    verified_model = profile.get("verified_model") or ""
    verified_models = [
        model for model in (profile.get("verified_models") or []) if isinstance(model, str)
    ]
    verified_at = profile.get("transport_verified_at") or ""
    verified_revision = int(profile.get("transport_verified_revision") or -1)
    credential_revision = int(profile.get("credential_revision") or 0)
    verified_identity = profile.get("transport_verified_identity")
    credential_identity = profile.get("credential_identity")
    plan_type = profile.get("plan_type") or ""

    # Readiness is intentionally stricter than signed-in: evidence belongs to
    # the currently valid credential and to the selected model, not merely to a
    # historical successful request.
    selected_model_ready = (
        transport_verified
        and bool(verified_model)
        and verified_model in verified_models
        and verified_revision == credential_revision
        and bool(credential_identity)
        and verified_identity == credential_identity
        and bool(access_token)
        and expires > _now()
    )

    def _status_payload(**values: Any) -> dict[str, Any]:
        payload = dict(values)
        payload.update(
            {
                "model_ready": selected_model_ready,
                "transport_status": (
                    "verified"
                    if selected_model_ready
                    else ("unverified" if access_token else "unavailable")
                ),
                "verified_models": verified_models,
            }
        )
        if plan_type:
            payload["plan_type"] = plan_type
        error_category = profile.get("last_error_category")
        error_at = profile.get("last_error_at")
        if error_category in _TRANSPORT_ERROR_CATEGORIES and isinstance(error_at, str):
            payload["last_error_category"] = error_category
            payload["last_error_at"] = error_at
        if selected_model_ready:
            payload.update(
                {
                    "model_ready": True,
                    "transport_status": "verified",
                    "verified_model": verified_model,
                    "verified_models": verified_models,
                    "transport_verified_at": verified_at,
                    "credential_revision": credential_revision,
                    "transport_verified_revision": verified_revision,
                }
            )
        return payload

    if not access_token:
        return _status_payload(
            signed_in=False,
            status="signed_out",
            account=profile.get("account") or "",
            expired=False,
            expires_at=expires_at,
        )

    if expires > _now():
        return _status_payload(
            signed_in=True,
            status="signed_in",
            account=profile.get("account") or "",
            expired=False,
            expires_at=expires_at,
        )

    # Token is expired.
    refresh_failed_flag = bool(profile.get("refresh_failed"))
    if refresh_token and not refresh_failed_flag:
        return _status_payload(
            signed_in=True,
            status="expired",
            account=profile.get("account") or "",
            expired=True,
            expires_at=expires_at,
        )

    return _status_payload(
        signed_in=True,
        status="refresh_failed",
        account=profile.get("account") or "",
        expired=True,
        expires_at=expires_at,
    )


def mark_transport_error(secrets: SecretStore, category: str) -> None:
    """Persist only a validated, non-secret upstream error category and timestamp."""
    if category not in _TRANSPORT_ERROR_CATEGORIES:
        return
    with secrets.transaction():
        profile = secrets.get(CODEX_PROFILE) or {}
        if not profile:
            return
        profile["last_error_category"] = category
        profile["last_error_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        secrets.put(CODEX_PROFILE, profile)


def mark_transport_verified(
    secrets: SecretStore,
    model: str,
    revision: Optional[int] = None,
    identity: Optional[str] = None,
    *,
    verified_at: Optional[str] = None,
) -> None:
    """Record a successful no-key transport without exposing credential material.

    Login alone never sets this flag.  It is written only after a provider request
    has completed successfully, so status consumers can distinguish OAuth login
    from an actually verified model transport.
    """
    state = _get_refresh_state(_canonical_profile_key(secrets))
    stale_status_identity: Optional[str] = None
    with state.cond:
        if state.invalidated and not state.refresh_allowed:
            return
        generation = state.generation
    try:
        with secrets.transaction():
            profile = secrets.get(CODEX_PROFILE) or {}
            if not profile.get("access_token"):
                return
            current_revision = int(profile.get("credential_revision") or 0)
            current_identity = profile.get("credential_identity")
            verified_identity = current_identity
            if revision is not None and revision != current_revision:
                return
            if identity is not None and identity != current_identity:
                return
            profile["transport_verified"] = True
            profile["verified_model"] = model
            verified_models = profile.get("verified_models")
            if not isinstance(verified_models, list):
                verified_models = []
            if model not in verified_models:
                verified_models.append(model)
            profile["verified_models"] = verified_models
            profile["transport_verified_revision"] = current_revision
            profile["transport_verified_identity"] = current_identity
            profile["transport_verified_at"] = verified_at or datetime.datetime.now(
                datetime.timezone.utc
            ).isoformat()
            secrets.put(CODEX_PROFILE, profile)
    except Exception:
        logger.error("Codex transport status storage failed")
        return
    with state.cond:
        if state.generation != generation:
            # A logout/login raced the write.  Remove only evidence belonging
            # to the credential that was verified by this callback.
            stale_status_identity = verified_identity
    if stale_status_identity:
        try:
            with secrets.transaction():
                current = secrets.get(CODEX_PROFILE) or {}
                if current.get("credential_identity") == stale_status_identity:
                    current.pop("transport_verified", None)
                    current.pop("verified_model", None)
                    current.pop("verified_models", None)
                    current.pop("transport_verified_revision", None)
                    current.pop("transport_verified_identity", None)
                    secrets.put(CODEX_PROFILE, current)
        except Exception:
            logger.error("Codex stale transport status cleanup failed")


def access_token_with_revision(
    secrets: SecretStore,
) -> Optional[tuple[str, int, Optional[str]]]:
    """Resolve token, credential revision, and identity atomically."""
    # Keep the token and revision in one store transaction so a callback cannot
    # pair credentials from different generations.
    with secrets.transaction():
        token = access_token(secrets)
        if not token:
            return None
        profile = secrets.get(CODEX_PROFILE) or {}
        return (
            token,
            int(profile.get("credential_revision") or 0),
            profile.get("credential_identity"),
        )


def logout(secrets: SecretStore) -> dict[str, Any]:
    # Keep the state object stable so an in-flight leader still has the state
    # whose generation it captured.  Do not clear ``refreshing`` here: the
    # leader owns that lifecycle and will notify waiters in its finally block.
    state = _get_refresh_state(_canonical_profile_key(secrets))
    with state.cond:
        _advance_generation(state)
        # A callback that is still exchanging an authorization code must not
        # recreate credentials after this logout completes.
        state.active_login_operation = None
        # Block the in-memory fast path before attempting deletion.  If the
        # store fails, the persisted profile may still contain a usable token.
        state.invalidated = True
        state.refresh_allowed = False
    # Do not hold state.cond while waiting for a refresh transaction: the
    # refresh finalizer needs that condition to observe the invalidation.
    try:
        with secrets.transaction(timeout=_LIFECYCLE_STORE_TIMEOUT):
            # The public logout contract is full profile deletion.  The
            # generation/revocation state above protects this delete from
            # stale callbacks and refreshes recreating it.
            secrets.delete(CODEX_PROFILE)
    except Exception:
        # Do not include exception text: a custom store could put secrets
        # in its exception message.
        logger.error("Codex credential deletion failed during logout")
        return {
            "ok": False,
            "signed_in": False,
            "error": "Unable to delete Codex credentials",
        }
    return {"ok": True, "signed_in": False}


def _set_refresh_failed(
    secrets: SecretStore,
    failed: bool = True,
    *,
    expected_identity: Optional[str] = None,
    expected_revision: Optional[int] = None,
) -> None:
    """Persist or clear the ``refresh_failed`` flag in the profile."""
    try:
        profile = secrets.get(CODEX_PROFILE) or {}
        if profile:
            if expected_identity is not None and profile.get("credential_identity") != expected_identity:
                return
            if expected_revision is not None and int(profile.get("credential_revision") or 0) != expected_revision:
                return
            profile["refresh_failed"] = failed
            secrets.put(CODEX_PROFILE, profile)
    except Exception:
        logger.error("Codex refresh status storage failed")


def access_token(secrets: SecretStore) -> Optional[str]:
    """Resolve a valid access token, refreshing near expiry. Returns None when
    signed out or the session can't be renewed."""
    state = _get_refresh_state(_canonical_profile_key(secrets))
    with state.cond:
        _scrub_completed_state_locked(state)
        if state.invalidated and not state.refresh_allowed:
            return None
        profile = secrets.get(CODEX_PROFILE) or {}
        if not profile.get("access_token"):
            return None
        expires = _safe_float(profile.get("expires"))
        if not state.invalidated and expires > _now():
            return profile["access_token"]
    # Expired or about to expire: try refresh.
    return _refresh(secrets)


def _refresh(secrets: SecretStore) -> Optional[str]:
    """Single-flight token refresh per (SecretStore identity, profile).

    Only one thread per (secrets, profile) performs the HTTP call; all other concurrent
    callers wait on the profile's Condition and return the leader's result.
    Uses timeout on wait() and try/finally to guarantee cleanup.

    After acquiring the condition the leader re-reads the token expiry from
    SecretStore — if another thread already refreshed before the lock was
    acquired, the leader skips the HTTP call and returns the current token.

    Completed states are kept (not removed) with a timestamp so new callers can
    reuse the cached result without triggering a duplicate refresh.  States
    persist indefinitely, bounded by the number of configured profiles.

    Generation-safety: the leader captures ``state.generation`` before the HTTP
    call and verifies it still matches after.  If ``logout()``, ``clear_token()``,
    or ``complete_login()`` advanced the generation while the request was in
    flight the result is discarded without persisting tokens or setting
    ``refresh_failed`` on a newer session.
    """
    # Use stable SecretStore path (not id()) so different accounts never collide.
    state = _get_refresh_state(_canonical_profile_key(secrets))

    with state.cond:
        if state.invalidated and not state.refresh_allowed:
            return None
        profile = secrets.get(CODEX_PROFILE) or {}
        refresh_token = profile.get("refresh_token")
        if not refresh_token:
            return None

        # Re-read current token expiry under lock; another thread may have
        # already refreshed before this thread acquired the condition.
        expires = _safe_float(profile.get("expires"))
        if not state.invalidated and expires > _now():
            return profile.get("access_token")

        # Return cached result if a previous refresh completed recently.
        if state.completed:
            if _now() - state.timestamp < _REFRESH_STATE_TTL:
                return state.result
            # Stale completed state: reset for a new refresh cycle.
            _scrub_completed_state_locked(state)

        if state.refreshing:
            # Wait with timeout so a stuck leader's waiters eventually unblock.
            state.cond.wait(timeout=_REFRESH_WAIT_TIMEOUT)
            if state.refreshing:
                return None
            if state.completed:
                return state.result
            if state.invalidated and not state.refresh_allowed:
                return None
            # Past this point the leader's result was discarded (generation
            # mismatch).  Re-read the profile — the session may have been
            # logged out or re-logged as a different account.
            profile = secrets.get(CODEX_PROFILE) or {}
            refresh_token = profile.get("refresh_token")
            if not refresh_token:
                return None
            # Re-check token expiry — a new login may have stored a fresh
            # token while this thread was waiting.  Return it directly
            # without becoming the new leader.
            expires = _safe_float(profile.get("expires"))
            if expires > _now():
                return profile.get("access_token")

        state.refreshing = True
        state.result = None
        leader_gen = state.generation
        leader_identity = profile.get("credential_identity")
        leader_revision = int(profile.get("credential_revision") or 0)

    result: Optional[str] = None
    token_data: Any = None
    stored_in_transaction = False
    refresh_identity: Optional[str] = None
    try:
        # This transaction intentionally includes the network request.  The
        # refresh token is rotating/one-shot, so read -> request -> commit must
        # be one cross-process critical section.
        with secrets.transaction():
            current = secrets.get(CODEX_PROFILE) or {}
            current_expires = _safe_float(current.get("expires"))
            if current.get("access_token") and current_expires > _now():
                result = current.get("access_token")
            else:
                refresh_token = current.get("refresh_token")
                if refresh_token:
                    try:
                        resp = httpx.post(
                            CODEX_TOKEN_URL,
                            data={
                                "grant_type": "refresh_token",
                                "client_id": CODEX_CLIENT_ID,
                                "refresh_token": refresh_token,
                            },
                            timeout=_REFRESH_TIMEOUT,
                        )
                    except httpx.TimeoutException:
                        logger.warning("Codex token refresh timed out")
                    except httpx.RequestError:
                        logger.warning("Codex token refresh request failed")
                    except Exception:
                        logger.warning("Codex token refresh request failed")
                    else:
                        try:
                            if resp.status_code != 200:
                                logger.warning("Codex token refresh returned a non-success HTTP response")
                            else:
                                try:
                                    token_data = resp.json()
                                except Exception:
                                    logger.warning("Codex token refresh returned invalid JSON")
                                if isinstance(token_data, dict):
                                    stored_in_transaction = _store_tokens(secrets, token_data)
                                    if stored_in_transaction:
                                        committed = secrets.get(CODEX_PROFILE) or {}
                                        refresh_identity = committed.get("credential_identity")
                                        committed["refresh_failed"] = False
                                        secrets.put(CODEX_PROFILE, committed)
                                        result = (secrets.get(CODEX_PROFILE) or {}).get("access_token")
                        except Exception:
                            logger.warning("Codex token refresh response handling failed")
    finally:
        stale_result: Optional[str] = None
        mark_failed = False
        with state.cond:
            current_generation = leader_gen == state.generation
            if not current_generation:
                # Generation changed — discard the result without touching a
                # newer session. Store cleanup happens after releasing cond.
                stale_result = result
                result = None
                state.result = None
                state.completed = False
                state.timestamp = 0.0
            else:
                mark_failed = result is None and not stored_in_transaction

        if stale_result:
            try:
                with secrets.transaction():
                    current = secrets.get(CODEX_PROFILE) or {}
                    if (
                        current.get("access_token") == stale_result
                        and (
                            current.get("credential_identity") == refresh_identity
                            or (
                                refresh_identity is None
                                and leader_identity is None
                            )
                        )
                    ):
                        current["credential_revision"] = leader_revision + 1
                        current["credential_identity"] = _secrets.token_urlsafe(18)
                        current["expires"] = 0.0
                        current.pop("transport_verified", None)
                        current.pop("verified_model", None)
                        current.pop("verified_models", None)
                        current.pop("transport_verified_revision", None)
                        current.pop("transport_verified_identity", None)
                        secrets.put(CODEX_PROFILE, current)
            except Exception:
                logger.error("Codex stale refresh invalidation failed")
        elif mark_failed:
            _set_refresh_failed(
                secrets,
                True,
                expected_identity=leader_identity,
                expected_revision=leader_revision,
            )

        with state.cond:
            if leader_gen == state.generation:
                if token_data is not None and isinstance(token_data, dict) and result is None:
                    state.invalidated = True
                    state.refresh_allowed = True
                state.result = result
                state.completed = True
                state.timestamp = _now()
            else:
                state.result = None
                state.completed = False
                state.timestamp = 0.0
                result = None
            # Waiter release must not depend on persistence succeeding.
            state.refreshing = False
            state.cond.notify_all()
    return result


def clear_token(secrets: SecretStore) -> None:
    """Force the next ``access_token()`` call to attempt a refresh by clearing
    the stored expiry.

    Call this after receiving a 401 from the Responses API so that the resolver
    does not return a stale token on the retry.

    This does NOT clear the ``refreshing`` flag — if a refresh is currently
    in-flight this caller (or a subsequent one) will wait for it and, if the
    result is invalidated, become the new leader.
    """
    # The expiry write and generation/cache transition share one condition
    # critical section.  An in-flight refresh remains the owner of
    # ``refreshing`` and will be discarded by the generation check.
    state = _get_refresh_state(_canonical_profile_key(secrets))
    with state.cond:
        profile = secrets.get(CODEX_PROFILE) or {}
        expected_identity = profile.get("credential_identity")
        expected_revision = int(profile.get("credential_revision") or 0)
        _advance_generation(state)
    try:
        with secrets.transaction(timeout=_LIFECYCLE_STORE_TIMEOUT):
            profile = secrets.get(CODEX_PROFILE) or {}
            # Do not invalidate a newer login that raced this request.
            if profile and profile.get("credential_identity") == expected_identity and int(profile.get("credential_revision") or 0) == expected_revision:
                profile["credential_revision"] = expected_revision + 1
                profile["credential_identity"] = _secrets.token_urlsafe(18)
                profile.pop("transport_verified", None)
                profile.pop("verified_model", None)
                profile.pop("verified_models", None)
                profile.pop("transport_verified_revision", None)
                profile.pop("transport_verified_identity", None)
                profile["expires"] = 0.0
                secrets.put(CODEX_PROFILE, profile)
    except TimeoutError:
        # A refresh transaction may be holding the OS lock during HTTP.  Do
        # not deadlock lifecycle invalidation behind that request; the
        # generation change below makes its eventual result stale.
        with state.cond:
            state.invalidated = True
            state.refresh_allowed = True
        logger.error("Unable to persist Codex token invalidation")
        raise RuntimeError("Unable to persist Codex token invalidation") from None
    except Exception:
        # The old persisted expiry/token may still be present.  Keep
        # access_token fail-closed and let a later refresh recover if it has
        # a refresh token.
        with state.cond:
            state.invalidated = True
            state.refresh_allowed = True
        logger.error("Unable to persist Codex token invalidation")
        raise RuntimeError("Unable to persist Codex token invalidation") from None
    with state.cond:
        state.invalidated = False
        state.refresh_allowed = True
