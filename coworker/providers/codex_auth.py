"""Codex OAuth — PKCE login/refresh/logout for OpenAI Codex/ChatGPT models.

The Codex provider needs user-level OAuth tokens rather than an API key. This module
owns the login flow, credential storage (under ``provider:openai-codex``), and refresh.

Design is deliberately parallel to the OpenWorker Cloud PKCE flow (``cloud.py``) but
independent — Cloud sign-in and Codex OAuth are separate concerns with separate tokens,
so they never share a profile or state space.
"""

from __future__ import annotations

import base64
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

# Pending PKCE verifiers keyed by OAuth state; in-process only.
_pending_lock = threading.Lock()
_pending_logins: dict[str, dict[str, Any]] = {}
_PENDING_TTL = 600
_TOKEN_EXCHANGE_TIMEOUT = 15
_REFRESH_TIMEOUT = 15
_REFRESH_WAIT_TIMEOUT = 30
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

        # Advance the generation immediately before storage and clear cached
        # refresh fields while still holding the same condition.  _store_tokens
        # is intentionally inside this critical section so refresh finalization
        # cannot interleave with the login commit.
        _advance_generation(refresh_state)
        stored = _store_tokens(secrets, token_data)
        if not stored:
            refresh_state.invalidated = True
            refresh_state.refresh_allowed = False
            refresh_state.active_login_operation = None
            return {"ok": False, "error": "Token exchange returned malformed response"}
        refresh_state.invalidated = False
        refresh_state.refresh_allowed = True
        refresh_state.active_login_operation = None
        try:
            profile = secrets.get(CODEX_PROFILE) or {}
        except Exception:
            refresh_state.invalidated = True
            refresh_state.refresh_allowed = False
            refresh_state.active_login_operation = None
            logger.error("Codex token read failed")
            return {"ok": False, "error": "token storage failed"}
        return {
            "ok": True,
            "signed_in": stored,
            "account": profile.get("account", ""),
        }


def _store_tokens(secrets: SecretStore, token: Any) -> bool:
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
        profile["access_token"] = access_token_value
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
        # Best-effort account info from id_token (JWT payload)
        id_token = token.get("id_token", "")
        if id_token and isinstance(id_token, str):
            try:
                payload = id_token.split(".")[1]
                padded = payload + "=" * (-len(payload) % 4)
                import json as _json
                claims = _json.loads(base64.urlsafe_b64decode(padded))
                profile["account"] = claims.get("email") or claims.get("name") or ""
                profile["user_id"] = claims.get("sub") or ""
            except Exception:
                pass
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

    if not access_token:
        return {
            "signed_in": False,
            "status": "signed_out",
            "account": profile.get("account") or "",
            "expired": False,
            "expires_at": expires_at,
        }

    if expires > _now():
        return {
            "signed_in": True,
            "status": "signed_in",
            "account": profile.get("account") or "",
            "expired": False,
            "expires_at": expires_at,
        }

    # Token is expired.
    refresh_failed_flag = bool(profile.get("refresh_failed"))
    if refresh_token and not refresh_failed_flag:
        return {
            "signed_in": True,
            "status": "expired",
            "account": profile.get("account") or "",
            "expired": True,
            "expires_at": expires_at,
        }

    return {
        "signed_in": True,
        "status": "refresh_failed",
        "account": profile.get("account") or "",
        "expired": True,
        "expires_at": expires_at,
    }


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
        try:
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


def _set_refresh_failed(secrets: SecretStore, failed: bool = True) -> None:
    """Persist or clear the ``refresh_failed`` flag in the profile."""
    try:
        profile = secrets.get(CODEX_PROFILE) or {}
        if profile:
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

    # --- leader: do the HTTP call --------------------------------------------
    result: Optional[str] = None
    token_data: Any = None
    try:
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
            except Exception:
                logger.warning("Codex token refresh response handling failed")
    finally:
        with state.cond:
            try:
                if leader_gen != state.generation:
                    # Generation changed — discard result without persisting tokens,
                    # clearing newer credentials, or setting refresh_failed on a
                    # newer session.
                    state.result = None
                    state.completed = False
                    state.timestamp = 0.0
                else:
                    # Still the current generation: persist the result.  Storage is
                    # deliberately guarded here as well as in the helpers: a custom
                    # SecretStore or a test double may still raise from either call.
                    stored = False
                    if token_data is not None and isinstance(token_data, dict):
                        try:
                            stored = _store_tokens(secrets, token_data)
                        except Exception:
                            logger.error("Codex token storage failed")
                        if stored:
                            state.invalidated = False
                            state.refresh_allowed = True
                            try:
                                result = (secrets.get(CODEX_PROFILE) or {}).get("access_token")
                            except Exception:
                                logger.error("Codex token read failed")
                                result = None
                            try:
                                _set_refresh_failed(secrets, False)
                            except Exception:
                                logger.error("Codex refresh status storage failed")
                        else:
                            # The old profile, if any, must not become a
                            # usable fast-path token after a failed write.
                            state.invalidated = True
                            state.refresh_allowed = True
                            try:
                                _set_refresh_failed(secrets, True)
                            except Exception:
                                logger.error("Codex refresh status storage failed")
                    else:
                        try:
                            _set_refresh_failed(secrets, True)
                        except Exception:
                            logger.error("Codex refresh status storage failed")
                    state.result = result
                    state.completed = True
                    state.timestamp = _now()
            except Exception:
                # Keep the state terminal even if an unexpected storage or state
                # operation escaped the guarded paths above.
                logger.error("Codex token refresh finalization failed")
                state.result = None
                state.completed = leader_gen == state.generation
                state.timestamp = _now() if state.completed else 0.0
            finally:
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
        _advance_generation(state)
        profile = secrets.get(CODEX_PROFILE) or {}
        if profile:
            profile["expires"] = 0.0
            try:
                secrets.put(CODEX_PROFILE, profile)
            except Exception:
                # The old persisted expiry/token may still be present.  Keep
                # access_token fail-closed and let a later refresh recover if
                # the profile has a refresh token.
                state.invalidated = True
                state.refresh_allowed = True
                logger.error("Unable to persist Codex token invalidation")
                raise RuntimeError("Unable to persist Codex token invalidation") from None
            state.invalidated = False
            state.refresh_allowed = True
