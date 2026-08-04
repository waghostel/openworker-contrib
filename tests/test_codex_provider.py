"""Tests for the Codex OAuth provider — conversion, response parsing, auth.

These tests use fake httpx transport; no real network calls or OAuth tokens needed.
"""

from __future__ import annotations

import json
import base64
import logging
import os
import subprocess
import sys
import threading
import time
from typing import Any, Optional
from unittest.mock import MagicMock, patch

import httpx
import pytest

from coworker.providers import AssistantTurn, CodexProvider, StreamChunk, ToolCall
from coworker.providers.codex_auth import (
    _CLOCK_SKEW_SECONDS,
    _pending_logins,
    _PENDING_TTL,
    _REFRESH_STATE_TTL,
    _REFRESH_TIMEOUT,
    _canonical_profile_key,
    _get_refresh_state,
    _refresh_states,
    _store_tokens,
    access_token,
    access_token_with_revision,
    begin_login,
    clear_token,
    complete_login,
    logout,
    mark_transport_verified,
    mark_transport_error,
    _get_refresh_state,
    status,
)
from coworker.providers.codex_provider import (
    CodexUpstreamError,
    _assistant_items,
    _extract_instructions,
    _parse_response,
    _parse_stream,
    _tool_result_item,
    _user_content,
    _validate_endpoint,
    _error_category,
)
from coworker.secrets import SecretStore


# -- auth tests ----------------------------------------------------------------


def test_auth_status_signed_out():
    secrets = SecretStore()
    st = status(secrets)
    assert st["signed_in"] is False
    assert st["account"] == ""


def test_auth_store_and_status():
    secrets = SecretStore()
    _store_tokens(
        secrets,
        {
            "access_token": "tok_abc",
            "refresh_token": "ref_xyz",
            "expires_in": 3600,
            "id_token": "eyJhbGciOiJub25lIiwidHlwIjoiSldUIn0.eyJlbWFpbCI6InVzZXJAZXhhbXBsZS5jb20iLCJzdWIiOiJ1c2VyXzEyMyJ9.",
        },
    )
    st = status(secrets)
    assert st["signed_in"] is True
    assert st["account"] == "user@example.com"
    assert st["expired"] is False


def test_refresh_rotation_is_serialized_across_independent_processes(tmp_path):
    """Two real Python processes must not submit the same rotating refresh token."""
    state = tmp_path / "state"
    state.mkdir()
    calls = tmp_path / "refresh-calls.log"
    release = tmp_path / "release-refresh"
    store = SecretStore(state / "secrets.json")
    store.put(
        "provider:openai-codex",
        {
            "type": "oauth",
            "access_token": "expired-access",
            "refresh_token": "rotating-refresh",
            "expires": time.time() - 10,
            "credential_revision": 1,
        },
    )
    child = r'''
import os
from types import SimpleNamespace
import httpx

def fake_post(*args, **kwargs):
    with open(os.environ["CODEX_TEST_CALLS"], "a", encoding="utf-8") as f:
        f.write("refresh\n")
    # Keep the first process inside the refresh transaction while the second
    # process is forced to contend for the same rotating-token lock.
    while not os.path.exists(os.environ["CODEX_TEST_RELEASE"]):
        import time
        time.sleep(0.05)
    return SimpleNamespace(
        status_code=200,
        json=lambda: {"access_token": "rotated-access", "refresh_token": "rotated-refresh", "expires_in": 3600},
    )

httpx.post = fake_post
from coworker.secrets import SecretStore
from coworker.providers.codex_auth import access_token
assert access_token(SecretStore())
'''
    env = os.environ.copy()
    env["COWORKER_STATE_DIR"] = str(state)
    env["CODEX_TEST_CALLS"] = str(calls)
    env["CODEX_TEST_RELEASE"] = str(release)
    env["PYTHONPATH"] = os.getcwd() + os.pathsep + env.get("PYTHONPATH", "")
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", child],
            cwd=os.getcwd(),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    deadline = time.time() + 10
    while not calls.exists() and time.time() < deadline:
        time.sleep(0.05)
    assert calls.exists()
    time.sleep(0.5)
    release.touch()
    results = [p.communicate(timeout=30) for p in processes]
    assert all(p.returncode == 0 for p in processes), [stderr for _, stderr in results]
    assert calls.read_text(encoding="utf-8").splitlines() == ["refresh"]
    assert store.get("provider:openai-codex")["refresh_token"] == "rotated-refresh"


def test_transport_readiness_requires_successful_model_request():
    secrets = SecretStore()
    _store_tokens(secrets, {"access_token": "tok_ready", "expires_in": 3600})

    before = status(secrets)
    assert before["signed_in"] is True
    assert before["model_ready"] is False
    assert before["transport_status"] == "unverified"

    mark_transport_verified(secrets, "chatgpt-4o")
    after = status(secrets)
    assert after["model_ready"] is True
    assert after["transport_status"] == "verified"
    assert after["verified_models"] == ["chatgpt-4o"]


def test_transport_callback_identity_blocks_logout_relogin_stale_revision(tmp_path):
    secrets = SecretStore(tmp_path / "secrets.json")
    _store_tokens(secrets, {"access_token": "old", "expires_in": 3600})
    old = secrets.get("provider:openai-codex")
    old_revision = old["credential_revision"]
    old_identity = old["credential_identity"]
    logout(secrets)
    _store_tokens(secrets, {"access_token": "new", "expires_in": 3600})
    refresh_state = _get_refresh_state(_canonical_profile_key(secrets))
    with refresh_state.cond:
        refresh_state.invalidated = False
        refresh_state.refresh_allowed = True
    current = secrets.get("provider:openai-codex")
    assert current["credential_revision"] == old_revision
    assert current["credential_identity"] != old_identity

    mark_transport_verified(secrets, "chatgpt-4o", old_revision, old_identity)
    assert status(secrets).get("model_ready") is not True
    assert "transport_verified" not in (secrets.get("provider:openai-codex") or {})

    mark_transport_verified(
        secrets,
        "chatgpt-4o",
        current["credential_revision"],
        current["credential_identity"],
    )
    assert status(secrets)["model_ready"] is True


def test_transport_readiness_rejects_stale_or_unselected_evidence():
    secrets = SecretStore()
    _store_tokens(secrets, {"access_token": "tok_ready", "expires_in": 3600})
    profile = secrets.get("provider:openai-codex")
    profile.update({"transport_verified": True, "verified_model": "chatgpt-4o", "verified_models": ["other-model"]})
    secrets.put("provider:openai-codex", profile)
    assert status(secrets).get("model_ready") is not True
    profile["verified_models"] = ["chatgpt-4o"]
    profile["expires"] = time.time() - 1
    secrets.put("provider:openai-codex", profile)
    assert status(secrets).get("model_ready") is not True


@pytest.mark.parametrize("body,category", [
    ("invalid token", "invalid_token"),
    ("model entitlement required", "entitlement"),
    ("quota exceeded", "quota"),
    ("unsupported parameter", "unsupported_feature"),
])
def test_upstream_error_categories(body, category):
    assert _error_category(400, body) == category


def test_mark_transport_error_validates_and_redacts_storage(tmp_path):
    secrets = SecretStore(tmp_path / "secrets.json")
    _store_tokens(secrets, {"access_token": "stored-secret", "expires_in": 3600})
    mark_transport_error(secrets, "quota")
    profile = secrets.get("provider:openai-codex")
    assert profile["last_error_category"] == "quota"
    assert isinstance(profile["last_error_at"], str)
    mark_transport_error(secrets, "raw upstream token stored-secret")
    assert secrets.get("provider:openai-codex")["last_error_category"] == "quota"
    assert "stored-secret" not in str(status(secrets))
    assert status(secrets)["last_error_category"] == "quota"


def test_access_token_and_revision_are_read_in_one_transaction(tmp_path):
    secrets = SecretStore(tmp_path / "secrets.json")
    _store_tokens(secrets, {"access_token": "tok_atomic", "expires_in": 3600})
    with patch.object(secrets, "transaction", wraps=secrets.transaction) as transaction:
        token, revision, identity = access_token_with_revision(secrets)
        assert token == "tok_atomic"
        assert revision == 1
        assert identity
    transaction.assert_called_once()


def test_account_id_requires_explicit_upstream_field(tmp_path):
    from coworker.providers.registry import build_provider_client

    secrets = SecretStore(tmp_path / "secrets.json")
    id_token = (
        "eyJhbGciOiJub25lIn0."
        + base64.urlsafe_b64encode(json.dumps({"email": "private@example.invalid", "sub": "subject-secret"}).encode()).decode().rstrip("=")
        + ".sig"
    )
    _store_tokens(secrets, {"access_token": "tok_account", "id_token": id_token, "expires_in": 3600})
    profile = secrets.get("provider:openai-codex")
    assert profile["account"] == "private@example.invalid"
    assert "account_id" not in profile
    _store_tokens(secrets, {"access_token": "tok_account_2", "accountId": "acct-explicit", "expires_in": 3600})
    assert secrets.get("provider:openai-codex")["account_id"] == "acct-explicit"
    provider = build_provider_client("openai-codex", {"account_id": "acct-explicit"}, secrets)
    assert provider._account_id == "acct-explicit"

    nested_id_token = (
        "eyJhbGciOiJub25lIn0."
        + base64.urlsafe_b64encode(
            json.dumps(
                {
                    "https://api.openai.com/auth": {
                        "chatgpt_account_id": "acct-nested",
                        "chatgpt_plan_type": "plus",
                        "chatgpt_user_id": "user-nested",
                    }
                }
            ).encode()
        ).decode().rstrip("=")
        + ".sig"
    )
    _store_tokens(
        secrets,
        {"access_token": "tok_account_3", "id_token": nested_id_token, "expires_in": 3600},
    )
    nested = secrets.get("provider:openai-codex")
    assert nested["account_id"] == "acct-nested"
    assert nested["plan_type"] == "plus"
    assert nested["user_id"] == "user-nested"


def test_auth_logout():
    secrets = SecretStore()
    _store_tokens(secrets, {"access_token": "tok_abc", "expires_in": 3600})
    assert status(secrets)["signed_in"] is True
    logout(secrets)
    assert status(secrets)["signed_in"] is False


def test_subscription_request_capture_and_public_mode_exclusion():
    captured = {}
    response = httpx.Response(
        200,
        json={"id": "r", "status": "completed", "output": []},
    )

    def capture(url, **kwargs):
        captured.update({"url": url, **kwargs})
        return response

    provider = CodexProvider(
        token_resolver=lambda: ("subscription-token", 7),
        transport="subscription",
        subscription_endpoint="https://subscription.example.test/backend-api/codex/responses",
        subscription_originator="test-originator",
        account_id="acct-123",
    )
    with patch("coworker.providers.codex_provider.httpx.post", side_effect=capture):
        provider.complete(model="chatgpt-4o", messages=[])
    assert captured["url"] == "https://subscription.example.test/backend-api/codex/responses"
    assert captured["headers"]["Originator"] == "test-originator"
    assert captured["headers"]["OAI-Product-Sku"] == "codex"
    assert captured["headers"]["ChatGPT-Account-Id"] == "acct-123"
    assert captured["json"]["store"] is False
    captured.clear()
    public = CodexProvider(token_resolver=lambda: "public-token")
    with patch("coworker.providers.codex_provider.httpx.post", side_effect=capture):
        public.complete(model="chatgpt-4o", messages=[])
    assert "Originator" not in captured["headers"]
    assert "OAI-Product-Sku" not in captured["headers"]
    assert "ChatGPT-Account-Id" not in captured["headers"]
    assert "store" not in captured["json"]
    with pytest.raises(ValueError, match="Untrusted endpoint host"):
        CodexProvider(
            token_resolver=lambda: "token",
            base_url="https://subscription.example.test/responses",
        )


def test_subscription_stream_request_contract_includes_subscription_fields():
    captured = {}

    class ResponseContext:
        def __enter__(self):
            return httpx.Response(
                200,
                content=(b'data: {"type":"response.completed","response":{"status":"completed"}}\n\n'
                         b'data: [DONE]\n\n'),
            )

        def __exit__(self, *args):
            return False

    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def stream(self, method, url, **kwargs):
            captured.update(url=url, **kwargs)
            return ResponseContext()

    provider = CodexProvider(
        token_resolver=lambda: "subscription-token",
        transport="subscription",
        subscription_endpoint="https://subscription.example.test/backend-api/codex/responses",
        account_id="acct-123",
    )
    with patch("coworker.providers.codex_provider.httpx.Client", return_value=Client()):
        list(provider.stream(model="chatgpt-4o", messages=[]))
    assert captured["json"]["stream"] is True
    assert captured["json"]["store"] is False
    assert captured["headers"]["OAI-Product-Sku"] == "codex"
    assert captured["headers"]["ChatGPT-Account-Id"] == "acct-123"


def test_provider_dynamic_account_id_and_malformed_success_are_safe():
    account = ["old-account"]
    errors = []
    provider = CodexProvider(
        token_resolver=lambda: "token",
        transport="subscription",
        subscription_endpoint="https://subscription.example.test/backend-api/codex/responses",
        account_id_resolver=lambda: account[0],
        on_transport_error=errors.append,
    )
    response = httpx.Response(200, text="not-json")
    with patch("coworker.providers.codex_provider.httpx.post", return_value=response) as request:
        with pytest.raises(CodexUpstreamError, match="invalid JSON"):
            provider.complete(model="chatgpt-4o", messages=[])
        assert request.call_args.kwargs["headers"]["ChatGPT-Account-Id"] == "old-account"
    assert errors == ["upstream"]

    account[0] = "new-account"
    response = httpx.Response(200, json={"id": "r", "status": "completed", "output": []})
    with patch("coworker.providers.codex_provider.httpx.post", return_value=response) as request:
        provider.complete(model="chatgpt-4o", messages=[])
    assert request.call_args.kwargs["headers"]["ChatGPT-Account-Id"] == "new-account"


def test_provider_redacts_oauth_callback_query_values(caplog):
    provider = CodexProvider(token_resolver=lambda: "token")
    response = httpx.Response(
        500,
        text="callback=http://127.0.0.1/codex/callback?code=secret-code&state=secret-state",
    )
    with caplog.at_level(logging.DEBUG, logger="coworker.codex_provider"):
        with patch("coworker.providers.codex_provider.httpx.post", return_value=response):
            with pytest.raises(CodexUpstreamError):
                provider.complete(model="chatgpt-4o", messages=[])
    assert "secret-code" not in caplog.text
    assert "secret-state" not in caplog.text


def test_subscription_default_construction_is_local_only():
    provider = CodexProvider(
        token_resolver=lambda: "token-never-used",
        transport="subscription",
    )
    assert provider._subscription_endpoint.startswith("https://chatgpt.com/")


@pytest.mark.parametrize(
    ("code", "category"),
    [
        ("invalid_token", "invalid_token"),
        ("entitlement", "entitlement"),
        ("quota", "quota"),
        ("unsupported_feature", "unsupported_feature"),
    ],
)
def test_stream_event_errors_are_safe_categories(code, category):
    secret = "upstream-token-secret"
    with pytest.raises(CodexUpstreamError) as raised:
        list(_parse_stream(iter([_sse_line({"type": "error", "code": code, "message": secret})])))
    assert raised.value.category == category
    assert secret not in str(raised.value)


def test_logout_delete_failure_fails_closed(reset_refresh_states, tmp_path):
    """A failed delete must not leave the persisted token usable."""
    secrets = SecretStore(tmp_path / "secrets.json")
    _store_tokens(secrets, {"access_token": "tok_logout", "expires_in": 3600})

    with patch.object(secrets, "delete", side_effect=OSError("delete failed")):
        result = logout(secrets)

    assert result["ok"] is False
    assert result["signed_in"] is False
    # The test double retained the profile; the in-memory revocation marker is
    # what prevents this old persisted value from becoming a fast-path token.
    assert secrets.get("provider:openai-codex")["access_token"] == "tok_logout"
    assert access_token(secrets) is None
    assert status(secrets)["signed_in"] is False
    state = _get_refresh_state(_canonical_profile_key(secrets))
    with state.cond:
        assert state.result is None
        assert state.completed is False
        assert state.refreshing is False
        assert state.invalidated is True


def test_failed_logout_releases_inflight_waiters(reset_refresh_states, tmp_path):
    """A failed delete still wakes refresh callers without returning a token."""
    secrets = SecretStore(tmp_path / "secrets.json")
    _expire_token(secrets)
    http_started = threading.Event()
    release_http = threading.Event()
    calls = []

    def _post(*args, **kwargs):
        calls.append(kwargs["data"]["grant_type"])
        if len(calls) == 1:
            http_started.set()
            assert release_http.wait(timeout=10)
        response = MagicMock()
        response.status_code = 500
        return response

    results = []
    with patch("coworker.providers.codex_auth.httpx.post", side_effect=_post):
        leader = threading.Thread(target=lambda: results.append(access_token(secrets)))
        leader.start()
        assert http_started.wait(timeout=5)
        waiter = threading.Thread(target=lambda: results.append(access_token(secrets)))
        waiter.start()

        with patch.object(secrets, "delete", side_effect=OSError("delete failed")):
            logout_result = []
            logout_thread = threading.Thread(target=lambda: logout_result.append(logout(secrets)))
            logout_thread.start()
            time.sleep(0.1)
            assert logout_thread.is_alive()
            release_http.set()
            logout_thread.join(timeout=10)
            assert not logout_thread.is_alive()
            result = logout_result[0]
        assert result["ok"] is False

        leader.join(timeout=5)
        waiter.join(timeout=5)
        assert not leader.is_alive()
        assert not waiter.is_alive()

    assert results == [None, None]
    state = _get_refresh_state(_canonical_profile_key(secrets))
    with state.cond:
        assert state.refreshing is False
        assert state.result is None
        assert state.invalidated is True


def test_logout_waits_for_refresh_and_deletes_profile(reset_refresh_states, tmp_path):
    secrets = SecretStore(tmp_path / "secrets.json")
    _expire_token(secrets)
    started = threading.Event()
    release = threading.Event()

    def _post(*args, **kwargs):
        started.set()
        assert release.wait(timeout=10)
        response = MagicMock(status_code=200)
        response.json.return_value = {
            "access_token": "rotated-after-logout",
            "refresh_token": "rotated-refresh",
            "expires_in": 3600,
        }
        return response

    with patch("coworker.providers.codex_auth.httpx.post", side_effect=_post):
        refresh_result = []
        refresh_thread = threading.Thread(target=lambda: refresh_result.append(access_token(secrets)))
        refresh_thread.start()
        assert started.wait(timeout=5)

        logout_result = []
        logout_thread = threading.Thread(target=lambda: logout_result.append(logout(secrets)))
        logout_thread.start()
        time.sleep(0.1)
        assert logout_thread.is_alive()
        release.set()
        refresh_thread.join(timeout=10)
        logout_thread.join(timeout=10)

    assert not refresh_thread.is_alive()
    assert not logout_thread.is_alive()
    assert logout_result == [{"ok": True, "signed_in": False}]
    assert refresh_result == [None]
    assert secrets.get("provider:openai-codex") is None


def test_clear_token_put_failure_fails_closed(reset_refresh_states, tmp_path):
    """A failed expiry write must not expose the old persisted token."""
    secrets = SecretStore(tmp_path / "secrets.json")
    _store_tokens(secrets, {"access_token": "tok_clear", "expires_in": 3600})

    with patch.object(secrets, "put", side_effect=OSError("put failed")):
        with pytest.raises(RuntimeError, match="persist Codex token invalidation"):
            clear_token(secrets)

    assert secrets.get("provider:openai-codex")["access_token"] == "tok_clear"
    assert access_token(secrets) is None
    assert status(secrets)["signed_in"] is False
    state = _get_refresh_state(_canonical_profile_key(secrets))
    with state.cond:
        assert state.result is None
        assert state.completed is False
        assert state.refreshing is False
        assert state.invalidated is True


def test_failed_clear_token_releases_inflight_waiters(reset_refresh_states, tmp_path):
    """A failed clear transition leaves the in-flight leader and waiter terminal."""
    secrets = SecretStore(tmp_path / "secrets.json")
    _expire_token(secrets)
    http_started = threading.Event()
    release_http = threading.Event()
    calls = []

    def _post(*args, **kwargs):
        calls.append(kwargs["data"]["grant_type"])
        if len(calls) == 1:
            http_started.set()
            assert release_http.wait(timeout=10)
        response = MagicMock()
        response.status_code = 500
        return response

    results = []

    with patch("coworker.providers.codex_auth.httpx.post", side_effect=_post):
        leader = threading.Thread(target=lambda: results.append(access_token(secrets)))
        leader.start()
        assert http_started.wait(timeout=5)
        waiter = threading.Thread(target=lambda: results.append(access_token(secrets)))
        waiter.start()

        with patch.object(secrets, "put", side_effect=OSError("put failed")):
            with pytest.raises(RuntimeError):
                clear_token(secrets)
        release_http.set()

        leader.join(timeout=5)
        waiter.join(timeout=5)
        assert not leader.is_alive()
        assert not waiter.is_alive()

    assert results == [None, None]
    state = _get_refresh_state(_canonical_profile_key(secrets))
    with state.cond:
        assert state.refreshing is False
        assert state.result is None


def test_canonical_profile_key_normalizes_case_portably(tmp_path):
    """Resolved equivalent Windows casing shares one state key when supported."""
    upper = SecretStore(tmp_path / "Secrets.json")
    lower = SecretStore(tmp_path / "secrets.json")
    if os.path.normcase("A") == os.path.normcase("a"):
        assert _canonical_profile_key(upper) == _canonical_profile_key(lower)
    else:
        # POSIX filesystems are case-sensitive; normcase must not collapse
        # distinct profiles merely to make this test pass.
        assert _canonical_profile_key(upper) != _canonical_profile_key(lower)


def test_auth_status_has_expires_at():
    """status() returns an expires_at ISO timestamp when signed in."""
    import datetime
    secrets = SecretStore()
    _store_tokens(secrets, {"access_token": "tok_abc", "expires_in": 3600})
    st = status(secrets)
    assert "expires_at" in st
    assert st["expires_at"] != ""
    # Parse as ISO datetime and confirm timezone is UTC
    dt = datetime.datetime.fromisoformat(st["expires_at"])
    assert dt.tzinfo is not None
    assert dt.tzinfo.utcoffset(dt) == datetime.timedelta(0), "expected UTC timezone"

    # Verify expires_at reflects the saved expires value
    profile = secrets.get("provider:openai-codex")
    saved_expires = profile["expires"]
    expected_dt = datetime.datetime.fromtimestamp(saved_expires, tz=datetime.timezone.utc)
    assert dt == expected_dt

    # Serialized status dict must NOT leak tokens
    st_str = json.dumps(st)
    assert "access_token" not in st_str
    assert "refresh_token" not in st_str
    assert "tok_abc" not in st_str
    # Also verify no JWT substring (starts with eyJ)
    assert "eyJ" not in st_str


def test_auth_status_expires_at_empty_when_signed_out():
    secrets = SecretStore()
    st = status(secrets)
    assert st["expires_at"] == ""


# -- OAuth edge tests ---------------------------------------------------------


def _clean_pending():
    _pending_logins.clear()


def test_complete_login_state_mismatch():
    """complete_login() with a non-existent state returns error."""
    _clean_pending()
    secrets = SecretStore()
    result = complete_login(secrets, code="some_code", state="nonexistent", redirect_uri="http://localhost/callback")
    assert result["ok"] is False
    assert "unknown" in result["error"].lower()


def test_complete_login_expired_state():
    """complete_login() with expired state returns error."""
    _clean_pending()
    secrets = SecretStore()
    _pending_logins["expired_state"] = {
        "verifier": "abc",
        "created": time.time() - _PENDING_TTL - 10,
        "redirect_uri": "http://localhost/callback",
    }
    result = complete_login(secrets, code="some_code", state="expired_state", redirect_uri="http://localhost/callback")
    assert result["ok"] is False
    assert "expired" in result["error"].lower()
    # State should be cleaned up
    assert "expired_state" not in _pending_logins


def test_complete_login_redirect_uri_mismatch():
    """complete_login() with wrong redirect_uri rejects without consuming state."""
    _clean_pending()
    secrets = SecretStore()
    _pending_logins["state_uri"] = {
        "verifier": "abc",
        "created": time.time(),
        "redirect_uri": "http://localhost/real_callback",
    }
    result = complete_login(secrets, code="some_code", state="state_uri", redirect_uri="http://localhost/wrong_callback")
    assert result["ok"] is False
    assert "mismatch" in result["error"].lower()
    # State must NOT be consumed
    assert "state_uri" in _pending_logins


def test_complete_login_network_timeout():
    """complete_login() must handle httpx.TimeoutException gracefully."""
    _clean_pending()
    secrets = SecretStore()
    _pending_logins["state_timeout"] = {
        "verifier": "abc",
        "created": time.time(),
        "redirect_uri": "http://localhost/callback",
    }

    def _raise_timeout(*args, **kwargs):
        raise httpx.TimeoutException("timed out", request=MagicMock())

    with patch("coworker.providers.codex_auth.httpx.post", side_effect=_raise_timeout):
        result = complete_login(secrets, code="c", state="state_timeout", redirect_uri="http://localhost/callback")

    assert result["ok"] is False
    assert "timeout" in result["error"].lower() or "failed" in result["error"].lower()


def test_complete_login_network_request_error():
    """complete_login() must handle httpx.RequestError gracefully."""
    _clean_pending()
    secrets = SecretStore()
    _pending_logins["state_reqerr"] = {
        "verifier": "abc",
        "created": time.time(),
        "redirect_uri": "http://localhost/callback",
    }

    def _raise_reqerr(*args, **kwargs):
        raise httpx.RequestError("connection refused", request=MagicMock())

    with patch("coworker.providers.codex_auth.httpx.post", side_effect=_raise_reqerr):
        result = complete_login(secrets, code="c", state="state_reqerr", redirect_uri="http://localhost/callback")

    assert result["ok"] is False
    assert "failed" in result["error"].lower()


def test_complete_login_exception_text_is_not_returned(caplog):
    """Unexpected transport errors must not expose their text to the API caller."""
    _clean_pending()
    secrets = SecretStore()
    _pending_logins["state_secret_error"] = {
        "verifier": "abc",
        "created": time.time(),
        "redirect_uri": "http://localhost/callback",
    }
    sentinel = "OAUTH_SENTINEL_SECRET"

    with caplog.at_level(logging.DEBUG, logger="coworker.codex_auth"):
        with patch(
            "coworker.providers.codex_auth.httpx.post",
            side_effect=RuntimeError(f"transport leaked {sentinel}"),
        ):
            result = complete_login(
                secrets,
                code="c",
                state="state_secret_error",
                redirect_uri="http://localhost/callback",
            )

    assert result == {"ok": False, "error": "token exchange request failed"}
    assert sentinel not in caplog.text


def test_token_storage_exception_text_is_not_logged(caplog, tmp_path):
    """SecretStore failures must use a fixed log message."""
    secrets = SecretStore(tmp_path / "secrets.json")
    sentinel = "STORAGE_SENTINEL_SECRET"

    with caplog.at_level(logging.DEBUG, logger="coworker.codex_auth"):
        with patch.object(secrets, "put", side_effect=OSError(f"write leaked {sentinel}")):
            assert _store_tokens(secrets, {"access_token": "tok_safe", "expires_in": 3600}) is False

    assert "Codex token storage failed" in caplog.text
    assert sentinel not in caplog.text


def test_refresh_exception_text_is_not_logged(reset_refresh_states, tmp_path, caplog):
    """Custom refresh transports must not put exception text in logs."""
    secrets = SecretStore(tmp_path / "secrets.json")
    _expire_token(secrets)
    sentinel = "REFRESH_SENTINEL_SECRET"

    with caplog.at_level(logging.DEBUG, logger="coworker.codex_auth"):
        with patch(
            "coworker.providers.codex_auth.httpx.post",
            side_effect=httpx.RequestError(f"request leaked {sentinel}"),
        ):
            assert access_token(secrets) is None

    assert "Codex token refresh request failed" in caplog.text
    assert sentinel not in caplog.text


def test_logout_exception_text_is_not_logged_or_returned(caplog, tmp_path):
    """SecretStore delete failures must not expose exception text."""
    secrets = SecretStore(tmp_path / "secrets.json")
    _store_tokens(secrets, {"access_token": "tok_logout", "expires_in": 3600})
    sentinel = "LOGOUT_SENTINEL_SECRET"

    with caplog.at_level(logging.DEBUG, logger="coworker.codex_auth"):
        with patch.object(secrets, "delete", side_effect=OSError(f"delete leaked {sentinel}")):
            result = logout(secrets)

    assert result == {
        "ok": False,
        "signed_in": False,
        "error": "Unable to delete Codex credentials",
    }
    assert sentinel not in caplog.text
    assert sentinel not in result["error"]


def _login_pending(state_name: str) -> None:
    _pending_logins[state_name] = {
        "verifier": "verifier",
        "created": time.time(),
        "redirect_uri": "http://localhost/callback",
    }


def _login_response(access: str, refresh: str, account: str) -> MagicMock:
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = {
        "access_token": access,
        "refresh_token": refresh,
        "expires_in": 3600,
        "id_token": (
            "eyJhbGciOiJub25lIiwidHlwIjoiSldUIn0."
            + base64.urlsafe_b64encode(json.dumps({"email": account}).encode()).decode().rstrip("=")
            + ".sig"
        ),
    }
    return response


def test_complete_login_last_initiated_wins_when_exchange_completes_out_of_order(
    reset_refresh_states,
):
    """A later login owns the commit even when its HTTP exchange finishes first."""
    _clean_pending()
    secrets = SecretStore()
    _login_pending("login-a")
    _login_pending("login-b")
    a_started = threading.Event()
    release_a = threading.Event()
    b_completed = threading.Event()
    results = {}

    def _post(*args, **kwargs):
        if kwargs["data"]["code"] == "code-a":
            a_started.set()
            assert release_a.wait(timeout=10)
            return _login_response("login-a-token", "login-a-refresh", "a@example.com")
        b_completed.set()
        return _login_response("login-b-token", "login-b-refresh", "b@example.com")

    def _run(name, code):
        try:
            results[name] = complete_login(
                secrets, code=code, state=f"login-{name}", redirect_uri="http://localhost/callback"
            )
        except BaseException as exc:
            results[name] = exc

    with patch("coworker.providers.codex_auth.httpx.post", side_effect=_post):
        worker_a = threading.Thread(target=_run, args=("a", "code-a"))
        worker_a.start()
        assert a_started.wait(timeout=5)

        worker_b = threading.Thread(target=_run, args=("b", "code-b"))
        worker_b.start()
        assert b_completed.wait(timeout=5)
        worker_b.join(timeout=5)
        assert not worker_b.is_alive()

        release_a.set()
        worker_a.join(timeout=5)
        assert not worker_a.is_alive()

    assert results["b"]["ok"] is True
    assert results["a"] == {"ok": False, "error": "sign-in superseded"}
    profile = secrets.get("provider:openai-codex")
    assert profile["access_token"] == "login-b-token"
    assert profile["refresh_token"] == "login-b-refresh"
    assert profile["account"] == "b@example.com"


def test_complete_login_logout_invalidates_inflight_exchange(reset_refresh_states):
    """Logout prevents an authorization callback already in flight from storing credentials."""
    _clean_pending()
    secrets = SecretStore()
    _login_pending("login-logout")
    exchange_started = threading.Event()
    release_exchange = threading.Event()
    result = []

    def _post(*args, **kwargs):
        exchange_started.set()
        assert release_exchange.wait(timeout=10)
        return _login_response("logout-token", "logout-refresh", "logout@example.com")

    with patch("coworker.providers.codex_auth.httpx.post", side_effect=_post):
        worker = threading.Thread(
            target=lambda: result.append(
                complete_login(
                    secrets,
                    code="code-logout",
                    state="login-logout",
                    redirect_uri="http://localhost/callback",
                )
            )
        )
        worker.start()
        assert exchange_started.wait(timeout=5)
        assert logout(secrets)["ok"] is True
        release_exchange.set()
        worker.join(timeout=5)
        assert not worker.is_alive()

    assert result == [{"ok": False, "error": "sign-in superseded"}]
    assert status(secrets)["signed_in"] is False
    assert secrets.get("provider:openai-codex") is None


def test_refresh_success():
    """access_token() successfully refreshes when token is expired and refresh succeeds."""
    secrets = SecretStore()
    # Store an expired token with a refresh_token
    _store_tokens(secrets, {
        "access_token": "old_token",
        "refresh_token": "ref_xyz",
        "expires_in": 0,  # immediately expired
    })
    # Manually adjust expires to be in the past
    profile = secrets.get("provider:openai-codex")
    profile["expires"] = time.time() - 10
    secrets.put("provider:openai-codex", profile)

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "access_token": "new_token",
        "expires_in": 3600,
    }

    with patch("coworker.providers.codex_auth.httpx.post", return_value=mock_resp) as mock_post:
        token = access_token(secrets)

    assert token == "new_token"
    # Verify the refresh call was made
    call_data = mock_post.call_args.kwargs["data"]
    assert call_data["grant_type"] == "refresh_token"
    assert call_data["refresh_token"] == "ref_xyz"


def test_refresh_failure():
    """access_token() returns None on refresh failure without raising."""
    secrets = SecretStore()
    _store_tokens(secrets, {
        "access_token": "old_token",
        "refresh_token": "ref_xyz",
        "expires_in": 0,
    })
    profile = secrets.get("provider:openai-codex")
    profile["expires"] = time.time() - 10
    secrets.put("provider:openai-codex", profile)

    mock_resp = MagicMock()
    mock_resp.status_code = 400
    mock_resp.content = b"{}"

    with patch("coworker.providers.codex_auth.httpx.post", return_value=mock_resp):
        token = access_token(secrets)

    assert token is None


def test_401_retry_succeeds():
    """complete() retries once on 401: clear_token called, second attempt uses new token."""
    token_state = {"token": "old_token", "call_count": 0}
    clear_called = []

    def mutable_token_resolver():
        token_state["call_count"] += 1
        return token_state["token"]

    def clear_cb():
        clear_called.append(True)
        # After clearing, the next resolve should return a new token
        token_state["token"] = "refreshed_token"

    provider = CodexProvider(
        token_resolver=mutable_token_resolver,
        codex_clear_token=clear_cb,
    )
    call_count = 0

    def side_effect(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            # First request uses old_token
            assert "Bearer old_token" in (kwargs.get("headers") or {}).get("Authorization", "")
            return httpx.Response(401)
        # Second request uses refreshed_token
        auth = (kwargs.get("headers") or {}).get("Authorization", "")
        assert "Bearer refreshed_token" in auth, f"expected refreshed_token, got {auth}"
        return httpx.Response(
            200,
            content=json.dumps({
                "id": "resp_1",
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "retried"}],
                    }
                ],
            }).encode(),
        )

    with patch("coworker.providers.codex_provider.httpx.post", side_effect=side_effect):
        turn = provider.complete(model="chatgpt-4o", messages=[])

    assert turn.text == "retried"
    assert call_count == 2
    assert len(clear_called) == 1, "clear_token must be called exactly once on 401"


def test_401_retry_fails_twice():
    """complete() raises RuntimeError when both attempts return 401 (only one retry)."""
    token_state = {"token": "tok", "call_count": 0}
    clear_called = []

    def mutable_token_resolver():
        token_state["call_count"] += 1
        return token_state["token"]

    def clear_cb():
        clear_called.append(True)

    provider = CodexProvider(
        token_resolver=mutable_token_resolver,
        codex_clear_token=clear_cb,
    )
    call_count = 0

    def side_effect(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        return httpx.Response(401)

    with patch("coworker.providers.codex_provider.httpx.post", side_effect=side_effect):
        with pytest.raises(RuntimeError, match="expired or invalid"):
            provider.complete(model="chatgpt-4o", messages=[])

    # Should have been called exactly twice: original + one retry (no more)
    assert call_count == 2
    assert len(clear_called) == 1, "clear_token must be called even on failed retry"


def test_token_resolver_none_error():
    """complete() raises 'sign in' error when token_resolver returns None (h test)."""
    provider = CodexProvider(token_resolver=lambda: None)
    with pytest.raises(RuntimeError, match="sign in"):
        provider.complete(model="chatgpt-4o", messages=[])


def test_token_timeout_clock_skew():
    """Verify _store_tokens applies clock skew (expires 60s early)."""
    secrets = SecretStore()
    # Store a token with expires_in=120
    _store_tokens(secrets, {
        "access_token": "tok_skew",
        "expires_in": 120,
    })
    profile = secrets.get("provider:openai-codex")
    stored_expires = profile["expires"]
    # The stored expiry should be now + 120 - _CLOCK_SKEW_SECONDS
    expected = time.time() + 120 - _CLOCK_SKEW_SECONDS
    assert abs(stored_expires - expected) < 2  # within 2 seconds


def test_redact_sensitive_refresh_token():
    """_redact_sensitive must mask refresh_token and id_token values."""
    from coworker.providers.codex_provider import _redact_sensitive
    text = 'refresh_token=ref_r4nd0m_v4lu3 and id_token=eyJhbGciOiJub25lIn0.eyJzdWIiOiIxMjM0In0.'
    result = _redact_sensitive(text)
    assert "<REDACTED>" in result
    assert "ref_r4nd0m_v4lu3" not in result
    assert "eyJhbGciOiJub25lIn0.eyJzdWIiOiIxMjM0In0." not in result


def test_redact_sensitive_json_refresh_token():
    """_redact_sensitive must mask refresh_token in JSON format preserving the key."""
    from coworker.providers.codex_provider import _redact_sensitive
    text = '{"refresh_token": "secret123"}'
    result = _redact_sensitive(text)
    assert '{"refresh_token": "<REDACTED>"}' == result


def test_redact_sensitive_json_id_token():
    """_redact_sensitive must mask id_token in JSON format preserving the key."""
    from coworker.providers.codex_provider import _redact_sensitive
    text = '{"id_token": "eyJ.xxx.yyy"}'
    result = _redact_sensitive(text)
    assert '{"id_token": "<REDACTED>"}' == result


def test_redact_sensitive_json_access_token():
    """_redact_sensitive must mask access_token in JSON format preserving the key."""
    from coworker.providers.codex_provider import _redact_sensitive
    text = '{"access_token": "tok_secret"}'
    result = _redact_sensitive(text)
    assert '{"access_token": "<REDACTED>"}' == result


def test_redact_sensitive_non_json_still_works():
    """Non-JSON format redaction still works alongside JSON patterns."""
    from coworker.providers.codex_provider import _redact_sensitive
    text = 'Bearer tok_abc and refresh_token=ref_xyz'
    result = _redact_sensitive(text)
    assert "tok_abc" not in result
    assert "ref_xyz" not in result


def test_redact_sensitive_nested_json():
    """_redact_sensitive must redact sensitive fields in nested JSON."""
    from coworker.providers.codex_provider import _redact_sensitive
    text = json.dumps({
        "access_token": "tok_s3cret",
        "meta": {"refresh_token": "ref_secret", "user": "alice"},
        "nested": {"deeper": {"id_token": "eyJhbGciOiJub25lIn0."}},
        "safe_key": "safe_value",
    })
    result = _redact_sensitive(text)
    parsed = json.loads(result)
    assert parsed["access_token"] == "<REDACTED>"
    assert parsed["meta"]["refresh_token"] == "<REDACTED>"
    assert parsed["nested"]["deeper"]["id_token"] == "<REDACTED>"
    assert parsed["safe_key"] == "safe_value"
    assert parsed["meta"]["user"] == "alice"


def test_redact_sensitive_escaped_quotes():
    """_redact_sensitive must handle strings with escaped quotes via JSON parsing."""
    from coworker.providers.codex_provider import _redact_sensitive
    text = '{"access_token": "tok_contains_\\"quotes\\"", "regular": "value"}'
    result = _redact_sensitive(text)
    # The regex-based approach would fail here because of escaped quotes
    assert '"<REDACTED>"' in result
    parsed = json.loads(result)
    assert parsed["access_token"] == "<REDACTED>"
    assert parsed["regular"] == "value"


def test_redact_sensitive_list_with_sensitive_keys():
    """_redact_sensitive must handle lists containing dicts with sensitive keys."""
    from coworker.providers.codex_provider import _redact_sensitive
    text = json.dumps([
        {"name": "token1", "access_token": "abc123"},
        {"name": "token2", "refresh_token": "def456"},
    ])
    result = _redact_sensitive(text)
    parsed = json.loads(result)
    assert parsed[0]["access_token"] == "<REDACTED>"
    assert parsed[1]["refresh_token"] == "<REDACTED>"
    assert parsed[0]["name"] == "token1"


def test_redact_sensitive_authorization_header():
    """_redact_sensitive must redact 'authorization' key in JSON."""
    from coworker.providers.codex_provider import _redact_sensitive
    text = '{"authorization": "Bearer sk-secret12345"}'
    result = _redact_sensitive(text)
    parsed = json.loads(result)
    assert parsed["authorization"] == "<REDACTED>"


def test_redact_sensitive_partial_json_falls_back():
    """Non-JSON strings or malformed JSON must fall back to regex patterns."""
    from coworker.providers.codex_provider import _redact_sensitive
    text = 'some text with Bearer tok_abc in it'
    result = _redact_sensitive(text)
    assert "tok_abc" not in result
    assert "<REDACTED>" in result


def test_store_tokens_missing_access_token_keeps_existing():
    """HTTP 200 with no access_token must NOT overwrite existing profile."""
    secrets = SecretStore()
    # First store a valid token
    _store_tokens(secrets, {
        "access_token": "tok_valid",
        "refresh_token": "ref_xyz",
        "expires_in": 3600,
    })
    assert status(secrets)["signed_in"] is True

    # Now simulate a refresh response that's missing access_token
    _store_tokens(secrets, {"expires_in": 3600})
    # Profile must still have the old token
    profile = secrets.get("provider:openai-codex")
    assert profile["access_token"] == "tok_valid"
    assert status(secrets)["signed_in"] is True


def test_refresh_missing_access_token_returns_none():
    """_refresh() must return None when the token endpoint returns 200 but no access_token."""
    secrets = SecretStore()
    _store_tokens(secrets, {
        "access_token": "old_token",
        "refresh_token": "ref_xyz",
        "expires_in": 0,
    })
    profile = secrets.get("provider:openai-codex")
    profile["expires"] = time.time() - 10
    secrets.put("provider:openai-codex", profile)

    # Mock a 200 response that has no access_token (like a bad refresh response)
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"expires_in": 3600}  # no access_token

    with patch("coworker.providers.codex_auth.httpx.post", return_value=mock_resp):
        token = access_token(secrets)

    assert token is None, "Expected None when refresh response lacks access_token"


def test_store_tokens_not_a_dict():
    """_store_tokens must return False when token is not a dict."""
    secrets = SecretStore()
    assert _store_tokens(secrets, None) is False
    assert _store_tokens(secrets, "string") is False
    assert _store_tokens(secrets, 42) is False
    assert _store_tokens(secrets, []) is False
    # Existing profile must NOT be overwritten
    _store_tokens(secrets, {"access_token": "valid_tok", "expires_in": 3600})
    assert status(secrets)["signed_in"] is True
    assert _store_tokens(secrets, None) is False
    profile = secrets.get("provider:openai-codex")
    assert profile is not None
    assert profile["access_token"] == "valid_tok"


def test_store_tokens_invalid_expires_in():
    """_store_tokens must use default 3600 when expires_in cannot be int()."""
    secrets = SecretStore()
    # expires_in is a string that can't be parsed as int
    assert _store_tokens(secrets, {
        "access_token": "tok_exp",
        "expires_in": "invalid",
    }) is True
    profile = secrets.get("provider:openai-codex")
    assert profile is not None
    expected = time.time() + 3600 - _CLOCK_SKEW_SECONDS
    assert abs(profile["expires"] - expected) < 2
    # Non-numeric types
    assert _store_tokens(secrets, {
        "access_token": "tok_exp2",
        "expires_in": None,
    }) is True
    assert _store_tokens(secrets, {
        "access_token": "tok_exp3",
        "expires_in": {"bad": "dict"},
    }) is True


def test_store_tokens_missing_refresh_token():
    """When refresh_token is missing from new token, old value must be preserved."""
    secrets = SecretStore()
    # Store with a refresh_token
    _store_tokens(secrets, {
        "access_token": "tok_old",
        "refresh_token": "ref_keep",
        "expires_in": 3600,
    })
    # Now store a new token without refresh_token
    _store_tokens(secrets, {
        "access_token": "tok_new",
        "expires_in": 3600,
    })
    profile = secrets.get("provider:openai-codex")
    assert profile is not None
    assert profile["access_token"] == "tok_new"
    assert profile["refresh_token"] == "ref_keep", "old refresh_token must be preserved"


def test_store_tokens_empty_refresh_token_not_stored():
    """Empty or non-string refresh_token must not overwrite stored value."""
    secrets = SecretStore()
    _store_tokens(secrets, {
        "access_token": "tok_a",
        "refresh_token": "ref_abc",
        "expires_in": 3600,
    })
    # Attempt to overwrite with empty refresh_token
    _store_tokens(secrets, {
        "access_token": "tok_b",
        "refresh_token": "",
        "expires_in": 3600,
    })
    profile = secrets.get("provider:openai-codex")
    assert profile is not None
    assert profile["refresh_token"] == "ref_abc"
    # Non-string type
    _store_tokens(secrets, {
        "access_token": "tok_c",
        "refresh_token": 123,
        "expires_in": 3600,
    })
    assert profile["refresh_token"] == "ref_abc"


def test_store_tokens_exception_safe():
    """Any unexpected exception in _store_tokens must not propagate."""
    secrets = SecretStore()
    # Secrets.put could fail; the function must catch and return False
    result = _store_tokens(secrets, {"access_token": "tok_safe", "expires_in": 3600})
    assert result is True  # normal case still works
    # Corrupted token dict that triggers unexpected errors
    class _BadDict(dict):
        def get(self, key, default=None):
            raise RuntimeError("unexpected failure")
    assert _store_tokens(secrets, _BadDict(access_token="bad")) is False


def test_clear_token_forces_refresh():
    """clear_token resets expires to 0 so next access_token triggers refresh."""
    secrets = SecretStore()
    _store_tokens(secrets, {
        "access_token": "tok_fresh",
        "refresh_token": "ref_fresh",
        "expires_in": 3600,
    })
    clear_token(secrets)
    profile = secrets.get("provider:openai-codex")
    assert profile["expires"] == 0.0

    # Now calling access_token() should trigger a refresh
    mock_refresh_resp = MagicMock()
    mock_refresh_resp.status_code = 200
    mock_refresh_resp.json.return_value = {
        "access_token": "refreshed_tok",
        "expires_in": 3600,
    }
    with patch("coworker.providers.codex_auth.httpx.post", return_value=mock_refresh_resp) as mock_post:
        new_token = access_token(secrets)
    assert new_token == "refreshed_tok"
    # Verify the refresh POST was made
    call_data = mock_post.call_args.kwargs["data"]
    assert call_data["grant_type"] == "refresh_token"
    assert call_data["refresh_token"] == "ref_fresh"


# -- concurrency / generation-safety tests --------------------------------------


@pytest.fixture(autouse=True)
def reset_refresh_states():
    _refresh_states.clear()
    yield
    _refresh_states.clear()


def _expire_token(secrets, access_token_val="old_token", refresh_token_val="ref_xyz"):
    """Helper: store an expired token for testing refresh paths."""
    _store_tokens(secrets, {
        "access_token": access_token_val,
        "refresh_token": refresh_token_val,
        "expires_in": 0,
    })
    profile = secrets.get("provider:openai-codex")
    profile["expires"] = time.time() - 10
    secrets.put("provider:openai-codex", profile)


def test_refresh_complete_login_atomic_commit(reset_refresh_states):
    """An old refresh cannot overwrite a token committed by complete_login."""
    _clean_pending()
    secrets = SecretStore()
    _expire_token(secrets, access_token_val="old_a", refresh_token_val="ref_a")

    refresh_started = threading.Event()
    release_refresh = threading.Event()
    calls = {"refresh": 0, "login": 0}

    def _post(*args, **kwargs):
        grant_type = kwargs["data"]["grant_type"]
        if grant_type == "refresh_token":
            calls["refresh"] += 1
            refresh_started.set()
            assert release_refresh.wait(timeout=10), "timed out waiting for refresh release"
            response = {"access_token": "stale_a", "refresh_token": "ref_stale", "expires_in": 3600}
        else:
            calls["login"] += 1
            response = {
                "access_token": "login_b",
                "refresh_token": "ref_b",
                "expires_in": 3600,
                "id_token": (
                    "eyJhbGciOiJub25lIiwidHlwIjoiSldUIn0."
                    "eyJlbWFpbCI6ImJAZXhhbXBsZS5jb20iLCJzdWIiOiJ1c2VyX2IifQ."
                ),
            }
        result = MagicMock()
        result.status_code = 200
        result.json.return_value = response
        return result

    _pending_logins["login-state"] = {
        "verifier": "verifier",
        "created": time.time(),
        "redirect_uri": "http://localhost/callback",
    }
    with patch("coworker.providers.codex_auth.httpx.post", side_effect=_post):
        refresh_result = [None]
        thread = threading.Thread(target=lambda: refresh_result.__setitem__(0, access_token(secrets)))
        thread.start()
        assert refresh_started.wait(timeout=5), "refresh HTTP call did not start"

        login_result = complete_login(
            secrets, code="oauth-code", state="login-state", redirect_uri="http://localhost/callback"
        )
        assert login_result["ok"] is True
        release_refresh.set()
        thread.join(timeout=10)
        assert not thread.is_alive()

    assert calls == {"refresh": 1, "login": 1}
    assert refresh_result[0] is None
    profile = secrets.get("provider:openai-codex")
    assert profile["access_token"] == "login_b"
    assert profile["refresh_token"] == "ref_b"
    assert profile["account"] == "b@example.com"
    state = _get_refresh_state(_canonical_profile_key(secrets))
    with state.cond:
        assert state.result is None
        assert state.completed is False


def test_completed_refresh_state_ttl_scrub(reset_refresh_states):
    """TTL expiry clears cached token fields without deleting state identity."""
    secrets = SecretStore()
    state = _get_refresh_state(_canonical_profile_key(secrets))
    with state.cond:
        state.completed = True
        state.result = "cached_token"
        state.timestamp = 100.0

    with patch("coworker.providers.codex_auth._now", return_value=100.0 + _REFRESH_STATE_TTL + 1):
        assert _get_refresh_state(_canonical_profile_key(secrets)) is state

    with state.cond:
        assert state.completed is False
        assert state.result is None
        assert state.timestamp == 0.0
    assert _refresh_states[_canonical_profile_key(secrets)] is state


def test_single_flight_refresh(reset_refresh_states):
    """Overlapping callers produce exactly one HTTP refresh request."""
    secrets = SecretStore()
    _expire_token(secrets)

    call_count = [0]
    workers_barrier = threading.Barrier(5)
    http_started = threading.Event()
    release_http = threading.Event()

    def _counting_post(*args, **kwargs):
        call_count[0] += 1
        http_started.set()
        assert release_http.wait(timeout=10), "timed out waiting for refresh release"
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "access_token": "refreshed_token",
            "expires_in": 3600,
        }
        return mock_resp

    with patch("coworker.providers.codex_auth.httpx.post", side_effect=_counting_post):
        results = []
        def _refresh_and_collect():
            workers_barrier.wait(timeout=10)
            results.append(access_token(secrets))

        threads = [threading.Thread(target=_refresh_and_collect) for _ in range(5)]
        for t in threads:
            t.start()
        assert http_started.wait(timeout=5), "HTTP call did not start"
        release_http.set()
        for t in threads:
            t.join(timeout=10)
            assert not t.is_alive()

    assert call_count[0] == 1
    assert all(r == "refreshed_token" for r in results)
    profile = secrets.get("provider:openai-codex")
    assert profile["access_token"] == "refreshed_token"
    assert profile["refresh_token"] == "ref_xyz"


def test_refresh_waiters_release_when_token_persistence_fails(reset_refresh_states, tmp_path):
    """A failed final write must still terminate the leader and every waiter."""
    secrets = SecretStore(tmp_path / "secrets.json")
    _expire_token(secrets)

    worker_count = 5
    workers_barrier = threading.Barrier(worker_count)
    http_started = threading.Event()
    release_http = threading.Event()
    results = []
    errors = []

    def _paused_post(*args, **kwargs):
        http_started.set()
        assert release_http.wait(timeout=10), "timed out waiting for refresh release"
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {"access_token": "new_token", "expires_in": 3600}
        return response

    def _worker():
        try:
            workers_barrier.wait(timeout=10)
            results.append(access_token(secrets))
        except BaseException as exc:
            errors.append(exc)

    with patch("coworker.providers.codex_auth.httpx.post", side_effect=_paused_post):
        threads = [threading.Thread(target=_worker) for _ in range(worker_count)]
        for thread in threads:
            thread.start()
        assert http_started.wait(timeout=5), "refresh HTTP call did not start"
        with patch.object(secrets, "put", side_effect=OSError("storage unavailable")):
            release_http.set()
            for thread in threads:
                thread.join(timeout=3)
                assert not thread.is_alive()

    assert errors == []
    assert results == [None] * worker_count
    state = _get_refresh_state(_canonical_profile_key(secrets))
    with state.cond:
        assert state.refreshing is False
        assert state.completed is True
        assert state.result is None


def test_canonical_secret_store_paths_share_single_flight(reset_refresh_states, tmp_path):
    """Equivalent SecretStore paths use one refresh state and one HTTP request."""
    canonical_path = tmp_path / "secrets.json"
    first = SecretStore(canonical_path)
    second = SecretStore(tmp_path / "nested" / ".." / "secrets.json")
    _expire_token(first)

    worker_count = 4
    workers_barrier = threading.Barrier(worker_count)
    http_started = threading.Event()
    release_http = threading.Event()
    call_count = [0]
    results = []

    def _counting_post(*args, **kwargs):
        call_count[0] += 1
        http_started.set()
        assert release_http.wait(timeout=10), "timed out waiting for refresh release"
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {"access_token": "shared_token", "expires_in": 3600}
        return response

    stores = [first, second, first, second]

    def _worker(index):
        workers_barrier.wait(timeout=10)
        results.append(access_token(stores[index]))

    with patch("coworker.providers.codex_auth.httpx.post", side_effect=_counting_post):
        threads = [threading.Thread(target=_worker, args=(index,)) for index in range(worker_count)]
        for thread in threads:
            thread.start()
        assert http_started.wait(timeout=5), "refresh HTTP call did not start"
        release_http.set()
        for thread in threads:
            thread.join(timeout=5)
            assert not thread.is_alive()

    assert call_count == [1]
    assert results == ["shared_token"] * worker_count
    assert _get_refresh_state(_canonical_profile_key(first)) is _get_refresh_state(
        _canonical_profile_key(second)
    )


def test_refresh_logout_during_inflight(reset_refresh_states):
    """Logout during an in-flight refresh must discard the refresh result."""
    secrets = SecretStore()
    _expire_token(secrets)

    http_started = threading.Event()
    http_continue = threading.Event()

    def _paused_post(*args, **kwargs):
        http_started.set()
        assert http_continue.wait(timeout=10), "timed out waiting for continue"
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "access_token": "stale_token",
            "expires_in": 3600,
        }
        return mock_resp

    with patch("coworker.providers.codex_auth.httpx.post", side_effect=_paused_post):
        refresh_result = [None]

        def _do_refresh():
            refresh_result[0] = access_token(secrets)

        t = threading.Thread(target=_do_refresh)
        t.start()

        assert http_started.wait(timeout=5), "HTTP call did not start"
        # Logout while refresh is in flight (generation advances, profile deleted)
        logout(secrets)
        # Release the HTTP response
        http_continue.set()
        t.join(timeout=5)
        assert not t.is_alive()

    # Profile must remain deleted
    assert status(secrets)["signed_in"] is False
    assert refresh_result[0] is None
    state = _get_refresh_state(_canonical_profile_key(secrets))
    with state.cond:
        assert state.result is None
        assert state.completed is False
        assert state.refreshing is False


def test_refresh_logout_relogin_during_inflight(reset_refresh_states):
    """Logout and re-login as a different account during in-flight refresh
    must not let the old refresh overwrite the new account's credentials."""
    secrets = SecretStore()
    _store_tokens(secrets, {
        "access_token": "old_token_a",
        "refresh_token": "ref_a",
        "expires_in": 0,
        "id_token": (
            "eyJhbGciOiJub25lIiwidHlwIjoiSldUIn0."
            "eyJlbWFpbCI6ImFAZXhhbXBsZS5jb20iLCJzdWIiOiJ1c2VyX2EifQ."
        ),
    })
    profile = secrets.get("provider:openai-codex")
    profile["expires"] = time.time() - 10
    secrets.put("provider:openai-codex", profile)

    http_started = threading.Event()
    http_continue = threading.Event()

    def _paused_post(*args, **kwargs):
        http_started.set()
        assert http_continue.wait(timeout=10), "timed out waiting for continue"
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "access_token": "stale_from_a",
            "expires_in": 3600,
            "refresh_token": "ref_new_from_a",
        }
        return mock_resp

    with patch("coworker.providers.codex_auth.httpx.post", side_effect=_paused_post):
        refresh_result = [None]

        def _do_refresh():
            refresh_result[0] = access_token(secrets)

        t = threading.Thread(target=_do_refresh)
        t.start()
        assert http_started.wait(timeout=5), "HTTP call did not start"

        # Logout account A
        logout(secrets)

        # Store account B (different credentials)
        _store_tokens(secrets, {
            "access_token": "tok_b",
            "refresh_token": "ref_b",
            "expires_in": 3600,
            "id_token": (
                "eyJhbGciOiJub25lIiwidHlwIjoiSldUIn0."
                "eyJlbWFpbCI6ImJAZXhhbXBsZS5jb20iLCJzdWIiOiJ1c2VyX2IifQ."
            ),
        })

        # Release account A's refresh response
        http_continue.set()
        t.join(timeout=5)
        assert not t.is_alive()

    # Account B's fields must remain intact
    profile = secrets.get("provider:openai-codex")
    assert profile["access_token"] == "tok_b"
    assert profile["refresh_token"] == "ref_b"
    assert profile.get("account") == "b@example.com"
    # The old in-flight refresh must not have set refresh_failed
    assert profile.get("refresh_failed") is not True


def test_clear_token_during_inflight(reset_refresh_states):
    """clear_token during in-flight refresh must discard stale generation;
    subsequent callers produce at most one new HTTP refresh."""
    secrets = SecretStore()
    _expire_token(secrets)

    http_calls = []
    first_http_started = threading.Event()
    first_http_continue = threading.Event()
    second_http_started = threading.Event()
    second_http_continue = threading.Event()

    def _controlled_post(*args, **kwargs):
        if not first_http_started.is_set():
            # First HTTP call (original generation)
            first_http_started.set()
            assert first_http_continue.wait(timeout=10), "timed out"
            http_calls.append("first")
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.json.return_value = {
                "access_token": "stale_from_first",
                "expires_in": 3600,
            }
            return mock_resp
        else:
            # Second HTTP call (new generation)
            second_http_started.set()
            assert second_http_continue.wait(timeout=10), "timed out"
            http_calls.append("second")
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.json.return_value = {
                "access_token": "fresh_token",
                "expires_in": 3600,
            }
            return mock_resp

    with patch("coworker.providers.codex_auth.httpx.post", side_effect=_controlled_post):
        # Start first refresh
        first_result = [None]

        def refresh_first():
            first_result[0] = access_token(secrets)

        t1 = threading.Thread(target=refresh_first)
        t1.start()
        assert first_http_started.wait(timeout=5), "first HTTP did not start"

        # Clear token while refresh is in flight.  It must wait for the refresh
        # transaction rather than fail merely because that transaction owns the
        # store lock.
        clear_result = []
        clear_thread = threading.Thread(
            target=lambda: clear_result.append(clear_token(secrets))
        )
        clear_thread.start()
        time.sleep(0.1)
        assert clear_thread.is_alive()

        # Release first HTTP call — its result should be discarded, then clear
        # commits the invalidation.
        first_http_continue.set()
        t1.join(timeout=5)
        clear_thread.join(timeout=5)
        assert not t1.is_alive()
        assert not clear_thread.is_alive()
        assert clear_result == [None]

        assert len(http_calls) == 1
        assert first_result[0] is None, "discarded generation should return None"

        # Now start 2 concurrent callers — only one should make HTTP call
        second_results = []

        def refresh_second():
            second_results.append(access_token(secrets))

        t2a = threading.Thread(target=refresh_second)
        t2b = threading.Thread(target=refresh_second)
        t2a.start()
        t2b.start()

        assert second_http_started.wait(timeout=5), "second HTTP did not start"
        second_http_continue.set()
        t2a.join(timeout=5)
        assert not t2a.is_alive()
        t2b.join(timeout=5)
        assert not t2b.is_alive()

    assert len(http_calls) == 2, "expected exactly one subsequent HTTP call"
    assert all(r == "fresh_token" for r in second_results)
    profile = secrets.get("provider:openai-codex")
    assert profile["access_token"] == "fresh_token"
    assert profile["refresh_token"] == "ref_xyz"
    assert profile["expires"] > time.time()


def test_stale_refresh_failure_after_relogin(reset_refresh_states):
    """A stale refresh failure after re-login must not set refresh_failed
    on the new profile."""
    secrets = SecretStore()
    _expire_token(secrets)

    http_started = threading.Event()
    http_continue = threading.Event()

    def _failing_post(*args, **kwargs):
        http_started.set()
        assert http_continue.wait(timeout=10), "timed out"
        mock_resp = MagicMock()
        mock_resp.status_code = 500
        return mock_resp

    with patch("coworker.providers.codex_auth.httpx.post", side_effect=_failing_post):
        refresh_result = [None]

        def _do_refresh():
            refresh_result[0] = access_token(secrets)

        t = threading.Thread(target=_do_refresh)
        t.start()
        assert http_started.wait(timeout=5), "HTTP call did not start"

        # Logout
        logout(secrets)

        # Login as a different account with fresh tokens
        _store_tokens(secrets, {
            "access_token": "tok_new",
            "refresh_token": "ref_new",
            "expires_in": 3600,
        })

        # Release the failing HTTP response
        http_continue.set()
        t.join(timeout=5)
        assert not t.is_alive()

    # New profile must NOT have refresh_failed set
    profile = secrets.get("provider:openai-codex")
    assert profile["access_token"] == "tok_new"
    assert profile.get("refresh_failed") is not True


# -- endpoint allowlist tests (work item 6) ------------------------------------


def test_validate_endpoint_rejects_unknown_host():
    """_validate_endpoint must reject unknown HTTPS host by default."""
    with pytest.raises(ValueError, match="Untrusted endpoint host|Set CODEX_API_BASE"):
        _validate_endpoint("https://custom-endpoint.example.com/v1/responses")


def test_validate_endpoint_custom_host_accepted_with_env(monkeypatch):
    """_validate_endpoint must accept a custom host when CODEX_API_BASE is set."""
    monkeypatch.setenv("CODEX_API_BASE", "https://custom-endpoint.example.com/v1/responses")
    # Should not raise
    _validate_endpoint("https://custom-endpoint.example.com/v1/responses")


# -- message conversion tests --------------------------------------------------


def test_user_content_string():
    assert _user_content("hello") == [{"type": "input_text", "text": "hello"}]


def test_user_content_empty():
    assert _user_content("") == []


def test_user_content_parts():
    parts = [{"type": "text", "text": "hi"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}}]
    result = _user_content(parts)
    assert len(result) == 2
    assert result[0] == {"type": "input_text", "text": "hi"}
    assert result[1] == {"type": "input_image", "image_url": "data:image/png;base64,abc"}


def test_assistant_items_text_only():
    msg = {"role": "assistant", "content": "hello"}
    items = _assistant_items(msg)
    assert len(items) == 1
    assert items[0]["type"] == "message"
    assert items[0]["role"] == "assistant"
    assert items[0]["content"] == [{"type": "output_text", "text": "hello"}]


def test_assistant_items_with_tool_calls():
    msg = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "read_file", "arguments": '{"path": "a.py"}'},
            }
        ],
    }
    items = _assistant_items(msg)
    # Text is empty so only a function_call item is produced.
    assert len(items) == 1
    assert items[0]["type"] == "function_call"
    assert items[0]["id"] == "call_1"
    assert items[0]["name"] == "read_file"
    assert items[0]["arguments"] == '{"path": "a.py"}'
    assert items[0]["status"] == "completed"


def test_tool_result_item():
    msg = {"role": "tool", "tool_call_id": "call_1", "content": '{"ok": true}'}
    item = _tool_result_item(msg)
    assert item["type"] == "function_call_output"
    assert item["call_id"] == "call_1"
    assert item["output"] == '{"ok": true}'


# -- _extract_instructions tests -----------------------------------------------


def test_extract_instructions_system_string():
    msgs = [{"role": "system", "content": "You are a helpful assistant."}]
    assert _extract_instructions(msgs) == "You are a helpful assistant."


def test_extract_instructions_developer_string():
    msgs = [{"role": "developer", "content": "Be concise."}]
    assert _extract_instructions(msgs) == "Be concise."


def test_extract_instructions_all_concatenated():
    msgs = [
        {"role": "system", "content": "First instruction."},
        {"role": "system", "content": "Second instruction."},
    ]
    assert _extract_instructions(msgs) == "First instruction.\nSecond instruction."


def test_extract_instructions_no_system():
    msgs = [{"role": "user", "content": "hi"}]
    assert _extract_instructions(msgs) is None


def test_extract_instructions_system_content_list():
    msgs = [
        {
            "role": "system",
            "content": [{"type": "text", "text": "Multipart instruction."}],
        }
    ]
    assert _extract_instructions(msgs) == "Multipart instruction."


def test_extract_instructions_empty_system():
    msgs = [{"role": "system", "content": ""}]
    assert _extract_instructions(msgs) is None


def test_tool_result_item_list_content():
    msg = {"role": "tool", "tool_call_id": "call_2", "content": [{"text": "result"}]}
    item = _tool_result_item(msg)
    assert item["type"] == "function_call_output"
    assert item["call_id"] == "call_2"
    assert '"text": "result"' in item["output"]


# -- response parsing tests ----------------------------------------------------


def _make_response(output: list[dict[str, Any]], status: str = "completed") -> dict:
    return {"id": "resp_1", "status": status, "output": output}


def test_parse_text_response():
    data = _make_response([
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "Hello, world!"}],
        }
    ])
    turn = _parse_response(data)
    assert turn.text == "Hello, world!"
    assert turn.tool_calls == []
    assert turn.finish_reason is None


def test_parse_function_call():
    data = _make_response([
        {
            "type": "function_call",
            "id": "fc_1",
            "name": "read_file",
            "arguments": '{"path": "a.py"}',
            "status": "completed",
        }
    ])
    turn = _parse_response(data)
    assert turn.text is None
    assert len(turn.tool_calls) == 1
    assert turn.tool_calls[0] == ToolCall(id="fc_1", name="read_file", arguments={"path": "a.py"})


def test_parse_incomplete():
    data = _make_response([], status="incomplete")
    data["incomplete_details"] = {"reason": "max_output_tokens"}
    with pytest.raises(CodexUpstreamError, match="incomplete"):
        _parse_response(data)


def test_parse_reasoning():
    data = _make_response([
        {
            "type": "message",
            "role": "assistant",
            "content": [
                {"type": "reasoning", "summary": [{"text": "thinking..."}]},
                {"type": "output_text", "text": "answer"},
            ],
        }
    ])
    turn = _parse_response(data)
    assert turn.reasoning == "thinking..."
    assert turn.text == "answer"


def test_parse_response_standalone_reasoning_item():
    """Standalone output item with type=reasoning must populate reasoning."""
    data = _make_response([
        {"type": "reasoning", "summary": [{"text": "deep thoughts"}]},
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "conclusion"}],
        },
    ])
    turn = _parse_response(data)
    assert turn.reasoning == "deep thoughts"
    assert turn.text == "conclusion"


def test_parse_response_reasoning_item_text_field():
    """Reasoning output item may use a direct 'text' field instead of summary."""
    data = _make_response([
        {"type": "reasoning", "text": "direct reasoning text"},
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "final"}],
        },
    ])
    turn = _parse_response(data)
    assert turn.reasoning == "direct reasoning text"


def test_parse_response_reasoning_both_sources():
    """Both message-content reasoning and standalone reasoning item are combined."""
    data = _make_response([
        {"type": "reasoning", "summary": [{"text": "item reasoning "}]},
        {
            "type": "message",
            "role": "assistant",
            "content": [
                {"type": "reasoning", "summary": [{"text": "content reasoning"}]},
                {"type": "output_text", "text": "hello"},
            ],
        },
    ])
    turn = _parse_response(data)
    assert turn.reasoning is not None
    assert "item reasoning" in turn.reasoning
    assert "content reasoning" in turn.reasoning


# -- stream parsing tests ------------------------------------------------------


def _sse_line(event: dict) -> str:
    return f"data: {json.dumps(event)}\n"


def test_stream_text_delta():
    lines = [
        _sse_line({"type": "response.output_text.delta", "delta": "Hello"}),
        _sse_line({"type": "response.output_text.delta", "delta": " world"}),
        _sse_line({"type": "response.completed", "status": "completed"}),
        "data: [DONE]\n",
    ]
    chunks = list(_parse_stream(iter(lines)))
    text_chunks = [c for c in chunks if c.text_delta]
    assert len(text_chunks) == 2
    assert text_chunks[0].text_delta == "Hello"
    assert text_chunks[1].text_delta == " world"
    final = chunks[-1]
    assert final.turn is not None
    assert final.turn.text == "Hello world"


def test_stream_function_call():
    lines = [
        _sse_line({"type": "response.function_call_arguments.delta", "item_id": "fc_1", "delta": '{"pat'}),
        _sse_line({"type": "response.function_call_arguments.delta", "item_id": "fc_1", "delta": 'h": "a.py"}'}),
        _sse_line({"type": "response.function_call_arguments.done", "item_id": "fc_1", "name": "read_file"}),
        _sse_line({"type": "response.completed", "status": "completed"}),
        "data: [DONE]\n",
    ]
    chunks = list(_parse_stream(iter(lines)))
    final = chunks[-1]
    assert final.turn is not None
    assert len(final.turn.tool_calls) == 1
    assert final.turn.tool_calls[0].name == "read_file"
    assert final.turn.tool_calls[0].arguments == {"path": "a.py"}


def test_stream_reasoning():
    lines = [
        _sse_line({"type": "response.reasoning.delta", "delta": "thinking"}),
        _sse_line({"type": "response.output_text.delta", "delta": "answer"}),
        _sse_line({"type": "response.completed", "status": "completed"}),
        "data: [DONE]\n",
    ]
    chunks = list(_parse_stream(iter(lines)))
    reasoning = [c for c in chunks if c.reasoning_delta]
    assert reasoning[0].reasoning_delta == "thinking"
    final = chunks[-1]
    assert final.turn is not None
    assert final.turn.reasoning == "thinking"


def test_stream_reasoning_output_item_added():
    """Standalone reasoning item via output_item.added + reasoning.delta + done."""
    lines = [
        _sse_line({
            "type": "output_item.added",
            "output_index": 0,
            "item": {"type": "reasoning", "id": "rsn_1"},
        }),
        _sse_line({"type": "response.reasoning.delta", "delta": "step by step"}),
        _sse_line({"type": "response.reasoning.delta", "delta": " final answer"}),
        _sse_line({
            "type": "output_item.done",
            "output_index": 0,
            "item": {"type": "reasoning", "id": "rsn_1"},
        }),
        _sse_line({"type": "response.output_text.delta", "delta": "done"}),
        _sse_line({"type": "response.completed", "status": "completed"}),
        "data: [DONE]\n",
    ]
    chunks = list(_parse_stream(iter(lines)))
    final = chunks[-1]
    assert final.turn is not None
    assert final.turn.reasoning == "step by step final answer"


def test_stream_reasoning_output_item_added_with_summary():
    """output_item.added for reasoning may carry initial summary text."""
    lines = [
        _sse_line({
            "type": "output_item.added",
            "output_index": 0,
            "item": {
                "type": "reasoning",
                "id": "rsn_2",
                "summary": [{"text": "initial summary "}],
            },
        }),
        _sse_line({"type": "response.reasoning.delta", "delta": "more thinking"}),
        _sse_line({
            "type": "output_item.done",
            "output_index": 0,
            "item": {"type": "reasoning", "id": "rsn_2"},
        }),
        _sse_line({"type": "response.completed", "status": "completed"}),
        "data: [DONE]\n",
    ]
    chunks = list(_parse_stream(iter(lines)))
    final = chunks[-1]
    assert final.turn is not None
    assert "initial summary" in (final.turn.reasoning or "")
    assert "more thinking" in (final.turn.reasoning or "")


def test_stream_reasoning_summary_delta():
    """reasoning_summary.delta events are handled like reasoning.delta."""
    lines = [
        _sse_line({"type": "response.reasoning_summary.delta", "delta": "summary thinking"}),
        _sse_line({"type": "response.output_text.delta", "delta": "result"}),
        _sse_line({"type": "response.completed", "status": "completed"}),
        "data: [DONE]\n",
    ]
    chunks = list(_parse_stream(iter(lines)))
    deltas = [c for c in chunks if c.reasoning_delta]
    assert len(deltas) == 1
    assert deltas[0].reasoning_delta == "summary thinking"
    final = chunks[-1]
    assert final.turn is not None
    assert final.turn.reasoning == "summary thinking"


# -- endpoint validation tests -------------------------------------------------


def test_endpoint_http_rejected():
    """http:// endpoints must be rejected with ValueError."""
    with pytest.raises(ValueError, match="HTTPS"):
        CodexProvider(token_resolver=lambda: "tok", base_url="http://api.openai.com/v1/responses")


def test_endpoint_empty_hostname_rejected():
    """URLs with empty hostname must be rejected."""
    with pytest.raises(ValueError, match="hostname"):
        CodexProvider(token_resolver=lambda: "tok", base_url="https:///v1/responses")


def test_endpoint_userinfo_rejected():
    """URLs with embedded credentials must be rejected."""
    with pytest.raises(ValueError, match="userinfo"):
        CodexProvider(token_resolver=lambda: "tok", base_url="https://user:pass@api.openai.com/v1/responses")


def test_endpoint_at_sign_empty_user_rejected():
    """https://@host/ URLs must be rejected (empty userinfo still has @)."""
    with pytest.raises(ValueError, match="userinfo"):
        CodexProvider(token_resolver=lambda: "tok", base_url="https://@api.openai.com/v1/responses")


def test_endpoint_at_sign_with_user_rejected():
    """https://user@host/ URLs must be rejected (no password but still userinfo)."""
    with pytest.raises(ValueError, match="userinfo"):
        CodexProvider(token_resolver=lambda: "tok", base_url="https://user@api.openai.com/v1/responses")


@pytest.mark.parametrize(
    ("endpoint", "reason"),
    [
        (
            "http://endpoint-user:endpoint-password@api.openai.com/v1/responses?secret=query",
            "HTTPS",
        ),
        (
            "https://endpoint-user:endpoint-password@/v1/responses?secret=query",
            "hostname",
        ),
        (
            "https://endpoint-user:endpoint-password@api.openai.com/v1/responses?secret=query",
            "userinfo",
        ),
        (
            "https://untrusted.example/v1/responses?username=endpoint-user&password=endpoint-password",
            "Untrusted endpoint host",
        ),
        (
            "https://[endpoint-user:endpoint-password/v1/responses",
            "malformed",
        ),
    ],
)
def test_endpoint_errors_redact_userinfo_and_query_secrets(endpoint, reason):
    """Endpoint validation errors must never echo credentials or query secrets."""
    with pytest.raises(ValueError, match=reason) as exc_info:
        CodexProvider(token_resolver=lambda: "tok", base_url=endpoint)

    message = str(exc_info.value)
    assert "endpoint-user" not in message
    assert "endpoint-password" not in message
    assert "secret=query" not in message


# -- CodexProvider integration tests (mocked httpx) ----------------------------

_FAKE_TOKEN = "fake_oauth_token"


def _mock_post(status_code=200, json_body=None):
    """Create a mock that replaces httpx.post with a canned response."""
    mock = MagicMock()
    body = json_body or {}
    mock.return_value = httpx.Response(
        status_code=status_code,
        content=json.dumps(body).encode(),
    )
    return mock


def test_provider_complete_text():
    provider = CodexProvider(token_resolver=lambda: _FAKE_TOKEN)
    with patch("coworker.providers.codex_provider.httpx.post", _mock_post(
        json_body={
            "id": "resp_1",
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Hello from Codex!"}],
                }
            ],
        }
    )):
        turn = provider.complete(
            model="chatgpt-4o",
            messages=[{"role": "user", "content": "hi"}],
        )
    assert isinstance(turn, AssistantTurn)
    assert turn.text == "Hello from Codex!"


def test_provider_complete_with_tools():
    provider = CodexProvider(token_resolver=lambda: _FAKE_TOKEN)
    with patch("coworker.providers.codex_provider.httpx.post", _mock_post(
        json_body={
            "id": "resp_2",
            "status": "completed",
            "output": [
                {
                    "type": "function_call",
                    "id": "fc_1",
                    "name": "read_file",
                    "arguments": '{"path": "test.txt"}',
                    "status": "completed",
                }
            ],
        }
    )):
        turn = provider.complete(
            model="chatgpt-4o",
            messages=[],
            tools=[{"type": "function", "function": {"name": "read_file", "description": "Read a file"}}],
        )
    assert turn.has_tool_calls
    assert turn.tool_calls[0].name == "read_file"
    assert turn.tool_calls[0].arguments == {"path": "test.txt"}


def test_provider_401_raises():
    provider = CodexProvider(token_resolver=lambda: _FAKE_TOKEN)
    with patch("coworker.providers.codex_provider.httpx.post", _mock_post(status_code=401)):
        with pytest.raises(RuntimeError, match="expired or invalid"):
            provider.complete(model="chatgpt-4o", messages=[])


def test_provider_non_stream_error_notifies_only_safe_category():
    categories = []
    provider = CodexProvider(
        token_resolver=lambda: _FAKE_TOKEN,
        on_transport_error=categories.append,
    )
    secret_body = {"error": "quota exceeded; Bearer upstream-secret"}
    with patch("coworker.providers.codex_provider.httpx.post", _mock_post(429, secret_body)):
        with pytest.raises(CodexUpstreamError) as raised:
            provider.complete(model="chatgpt-4o", messages=[])
    assert categories == ["quota"]
    assert "upstream-secret" not in str(raised.value)
    assert "Bearer" not in str(raised.value)


def test_provider_semantic_incomplete_notifies_category():
    categories = []
    provider = CodexProvider(
        token_resolver=lambda: _FAKE_TOKEN,
        on_transport_error=categories.append,
    )
    with patch(
        "coworker.providers.codex_provider.httpx.post",
        _mock_post(200, {"status": "incomplete", "incomplete_details": {"reason": "secret"}}),
    ):
        with pytest.raises(CodexUpstreamError):
            provider.complete(model="chatgpt-4o", messages=[])
    assert categories == ["incomplete"]


def test_provider_token_resolver_none():
    provider = CodexProvider(token_resolver=lambda: None)
    with pytest.raises(RuntimeError, match="sign in"):
        provider.complete(model="chatgpt-4o", messages=[])


@pytest.mark.parametrize("method", ["complete", "stream"])
def test_provider_does_not_request_after_logout_delete_failure(method):
    """A failed logout delete leaves token resolution fail-closed."""
    secrets = SecretStore()
    _store_tokens(secrets, {"access_token": "logout-token", "expires_in": 3600})
    with patch.object(secrets, "delete", side_effect=OSError("storage failure")):
        assert logout(secrets)["ok"] is False

    provider = CodexProvider(token_resolver=lambda: access_token(secrets))
    if method == "complete":
        request = MagicMock()
        with patch("coworker.providers.codex_provider.httpx.post", request):
            with pytest.raises(RuntimeError, match="sign in"):
                provider.complete(model="chatgpt-4o", messages=[])
        request.assert_not_called()
    else:
        client = MagicMock()
        client.__enter__.return_value = client
        with patch("coworker.providers.codex_provider.httpx.Client", return_value=client):
            with pytest.raises(RuntimeError, match="sign in"):
                list(provider.stream(model="chatgpt-4o", messages=[]))
        client.stream.assert_not_called()


@pytest.mark.parametrize("method", ["complete", "stream"])
def test_provider_does_not_retry_after_clear_token_put_failure(method):
    """A failed clear-token persistence blocks the authenticated retry."""
    secrets = SecretStore()
    _store_tokens(
        secrets,
        {"access_token": "clear-token", "refresh_token": "clear-refresh", "expires_in": 3600},
    )
    provider = CodexProvider(
        token_resolver=lambda: access_token(secrets),
        codex_clear_token=lambda: clear_token(secrets),
    )

    if method == "complete":
        request = MagicMock(return_value=httpx.Response(401))
        with patch("coworker.providers.codex_provider.httpx.post", request):
            with patch.object(secrets, "put", side_effect=OSError("storage failure")):
                with pytest.raises(RuntimeError, match="persist Codex token invalidation"):
                    provider.complete(model="chatgpt-4o", messages=[])
        assert request.call_count == 1
    else:
        client = MagicMock()
        client.__enter__.return_value = client
        response_context = client.stream.return_value
        response_context.__enter__.return_value = httpx.Response(401)
        with patch("coworker.providers.codex_provider.httpx.Client", return_value=client):
            with patch.object(secrets, "put", side_effect=OSError("storage failure")):
                with pytest.raises(RuntimeError, match="persist Codex token invalidation"):
                    list(provider.stream(model="chatgpt-4o", messages=[]))
        assert client.stream.call_count == 1


def test_provider_stream_text():
    sse_lines = [
        f"data: {json.dumps({'type': 'response.output_text.delta', 'delta': 'Hello'})}\n",
        f"data: {json.dumps({'type': 'response.completed', 'status': 'completed'})}\n",
        "data: [DONE]\n",
    ]
    content = "".join(sse_lines).encode()

    class _FakeClient:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        class _ResponseContext:
            def __enter__(self):
                return httpx.Response(200, content=content)
            def __exit__(self, *args):
                pass
        def stream(self, *args, **kwargs):
            return self._ResponseContext()

    provider = CodexProvider(token_resolver=lambda: _FAKE_TOKEN)
    with patch("coworker.providers.codex_provider.httpx.Client", return_value=_FakeClient()):
        chunks = list(provider.stream(model="chatgpt-4o", messages=[]))
    text = "".join(c.text_delta for c in chunks if c.text_delta)
    assert text == "Hello"
    assert any(c.turn is not None for c in chunks)


def test_provider_stream_http_error_notifies_redacted_category():
    categories = []

    class _FakeClient:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        class _ResponseContext:
            def __enter__(self):
                return httpx.Response(403, content=b'{"error":"invalid token Bearer stream-secret"}')
            def __exit__(self, *args):
                pass
        def stream(self, *args, **kwargs):
            return self._ResponseContext()

    provider = CodexProvider(
        token_resolver=lambda: _FAKE_TOKEN,
        on_transport_error=categories.append,
    )
    with patch("coworker.providers.codex_provider.httpx.Client", return_value=_FakeClient()):
        with pytest.raises(CodexUpstreamError) as raised:
            list(provider.stream(model="chatgpt-4o", messages=[]))
    assert categories == ["invalid_token"]
    assert "stream-secret" not in str(raised.value)


def test_provider_stream_cancellation_closes_http_context():
    """Closing a Codex stream generator must unwind both HTTP contexts."""
    closed = {"client": False, "response": False}

    class _ResponseContext:
        status_code = 200
        text = ""

        def __enter__(self):
            return self

        def __exit__(self, *args):
            closed["response"] = True

        def iter_lines(self):
            yield 'data: {"type":"response.output_text.delta","delta":"hello"}'
            while True:
                yield ""

    class _FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            closed["client"] = True

        def stream(self, *args, **kwargs):
            return _ResponseContext()

    provider = CodexProvider(token_resolver=lambda: _FAKE_TOKEN)
    with patch("coworker.providers.codex_provider.httpx.Client", return_value=_FakeClient()):
        stream = provider.stream(model="chatgpt-4o", messages=[])
        next(stream)
        stream.close()

    assert closed == {"client": True, "response": True}


# -- Fix regression: call_id on assistant items ---------------------------------


def test_assistant_items_has_call_id():
    """function_call items must carry both ``id`` and ``call_id`` for Responses API."""
    msg = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "call_test",
                "type": "function",
                "function": {"name": "test_tool", "arguments": "{}"},
            }
        ],
    }
    items = _assistant_items(msg)
    assert len(items) == 1
    assert items[0]["type"] == "function_call"
    assert items[0]["id"] == "call_test"
    assert items[0]["call_id"] == "call_test"


# -- Fix: malformed arguments use parsed_error ----------------------------------


def test_parse_response_malformed_arguments():
    data = {
        "id": "resp_bad",
        "status": "completed",
        "output": [
            {
                "type": "function_call",
                "id": "fc_bad",
                "name": "bad_tool",
                "arguments": "{invalid json}",
                "status": "completed",
            }
        ],
    }
    turn = _parse_response(data)
    assert len(turn.tool_calls) == 1
    assert turn.tool_calls[0].arguments == {}
    assert turn.tool_calls[0].parsed_error is not None


def test_parse_stream_malformed_arguments():
    lines = [
        _sse_line({"type": "response.function_call_arguments.delta", "item_id": "fc_bad", "delta": "{invalid"}),
        _sse_line({"type": "response.function_call_arguments.done", "item_id": "fc_bad", "name": "bad_tool"}),
        _sse_line({"type": "response.completed", "status": "completed"}),
        "data: [DONE]\n",
    ]
    chunks = list(_parse_stream(iter(lines)))
    final = chunks[-1]
    assert final.turn is not None
    assert len(final.turn.tool_calls) == 1
    assert final.turn.tool_calls[0].arguments == {}
    assert final.turn.tool_calls[0].parsed_error is not None


# -- Fix: stream metadata from nested response object ---------------------------


def test_stream_completed_metadata_from_nested_response():
    lines = [
        _sse_line({
            "type": "response.completed",
            "response": {
                "id": "resp_nested",
                "model": "chatgpt-4o",
                "status": "completed",
                "usage": {"prompt_tokens": 10, "completion_tokens": 20},
            },
        }),
        "data: [DONE]\n",
    ]
    chunks = list(_parse_stream(iter(lines)))
    final = chunks[-1]
    assert final.turn is not None
    assert final.turn.extras.get("id") == "resp_nested"
    assert final.turn.extras.get("model") == "chatgpt-4o"
    assert final.turn.extras.get("usage") == {"prompt_tokens": 10, "completion_tokens": 20}


# -- Fix: tool_choice supports more formats -------------------------------------


def test_convert_tool_choice_none():
    assert CodexProvider._convert_tool_choice(None) is None
    assert CodexProvider._convert_tool_choice("auto") is None


def test_convert_tool_choice_none_string():
    result = CodexProvider._convert_tool_choice("none")
    assert result == {"type": "none"}


def test_convert_tool_choice_required():
    result = CodexProvider._convert_tool_choice("required")
    assert result == {"type": "required"}


def test_convert_tool_choice_function_dict_with_function_wrapper():
    result = CodexProvider._convert_tool_choice(
        {"type": "function", "function": {"name": "read_file"}}
    )
    assert result == {"type": "function", "name": "read_file"}


def test_convert_tool_choice_function_dict_with_name():
    result = CodexProvider._convert_tool_choice(
        {"type": "function", "name": "read_file"}
    )
    assert result == {"type": "function", "name": "read_file"}


def test_convert_tool_choice_raises_on_unknown_string():
    import pytest
    with pytest.raises(ValueError):
        CodexProvider._convert_tool_choice("unknown")


def test_convert_tool_choice_raises_on_unknown_dict():
    import pytest
    with pytest.raises(ValueError):
        CodexProvider._convert_tool_choice({"type": "something_else"})


# -- _codex_settings alias tests ----------------------------------------------

def test_codex_settings_max_tokens_aliased():
    from coworker.providers.codex_provider import _codex_settings
    result = _codex_settings({"max_tokens": 1000})
    assert result == {"max_output_tokens": 1000}


def test_codex_settings_drops_unknown():
    from coworker.providers.codex_provider import _codex_settings
    result = _codex_settings({"unknown_param": 42, "temperature": 0.5})
    assert "unknown_param" not in result
    assert result.get("temperature") == 0.5


def test_codex_settings_alias_and_direct():
    from coworker.providers.codex_provider import _codex_settings
    result = _codex_settings({"max_tokens": 500, "top_p": 0.9})
    assert result == {"max_output_tokens": 500, "top_p": 0.9}


# -- parsed_error persistence tests -------------------------------------------

def test_assistant_message_persists_parsed_error():
    from coworker.engine import _assistant_message
    tc = ToolCall(id="tc_1", name="bad_tool", arguments={}, parsed_error="Invalid JSON")
    turn = AssistantTurn(tool_calls=[tc])
    msg = _assistant_message(turn)
    assert msg["tool_calls"][0]["parsed_error"] == "Invalid JSON"


def test_assistant_message_no_parsed_error():
    from coworker.engine import _assistant_message
    tc = ToolCall(id="tc_1", name="good_tool", arguments={"path": "test.txt"})
    turn = AssistantTurn(tool_calls=[tc])
    msg = _assistant_message(turn)
    assert "parsed_error" not in msg["tool_calls"][0]


# -- Fix: SSE event name prefix compatibility (response.*) ---------------------


def test_parse_stream_prefixed_output_item_added():
    """output_item.added with response. prefix must be handled identically."""
    lines = [
        _sse_line({
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {"type": "reasoning", "id": "rsn_pref", "summary": [{"text": "prefixed reasoning "}]},
        }),
        _sse_line({"type": "response.reasoning.delta", "delta": "more thinking"}),
        _sse_line({"type": "response.completed", "status": "completed"}),
        "data: [DONE]\n",
    ]
    chunks = list(_parse_stream(iter(lines)))
    final = chunks[-1]
    assert final.turn is not None
    assert "prefixed reasoning" in (final.turn.reasoning or "")
    assert "more thinking" in (final.turn.reasoning or "")


def test_parse_stream_prefixed_output_item_done():
    """output_item.done with response. prefix must be handled identically."""
    lines = [
        _sse_line({
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {"type": "function_call", "id": "fc_pref", "call_id": "call_pref", "name": "test_tool"},
        }),
        _sse_line({"type": "response.function_call_arguments.delta", "item_id": "fc_pref", "delta": '{"key": "val"}'}),
        _sse_line({
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {"type": "function_call", "id": "fc_pref", "call_id": "call_pref", "name": "test_tool"},
        }),
        _sse_line({"type": "response.completed", "status": "completed"}),
        "data: [DONE]\n",
    ]
    chunks = list(_parse_stream(iter(lines)))
    final = chunks[-1]
    assert final.turn is not None
    assert len(final.turn.tool_calls) == 1
    assert final.turn.tool_calls[0].name == "test_tool"
    assert final.turn.tool_calls[0].arguments == {"key": "val"}


def test_parse_stream_reasoning_summary_text_delta():
    """reasoning_summary_text.delta (alternative event name) must be handled."""
    lines = [
        _sse_line({"type": "response.reasoning_summary_text.delta", "delta": "summary via alt name "}),
        _sse_line({"type": "response.output_text.delta", "delta": "answer"}),
        _sse_line({"type": "response.completed", "status": "completed"}),
        "data: [DONE]\n",
    ]
    chunks = list(_parse_stream(iter(lines)))
    deltas = [c for c in chunks if c.reasoning_delta]
    assert len(deltas) == 1
    assert deltas[0].reasoning_delta == "summary via alt name "
    final = chunks[-1]
    assert final.turn is not None
    assert "summary via alt name" in (final.turn.reasoning or "")


# -- Fix: malformed output item protection ------------------------------------


def test_parse_response_malformed_output_items():
    """Non-dict entries in output list must be skipped without error."""
    data = {
        "id": "resp_mal",
        "status": "completed",
        "output": [
            None,
            "string_entry",
            42,
            {
                "type": "message",
                "role": "assistant",
                "content": [
                    None,
                    "bad_part",
                    {"type": "output_text", "text": "valid text"},
                ],
            },
            {},
        ],
    }
    turn = _parse_response(data)
    assert turn.text == "valid text"
    assert turn.finish_reason is None


def test_parse_response_malformed_output_all_bad():
    """All non-dict output entries must produce no error and return empty turn."""
    data = {
        "id": "resp_all_bad",
        "status": "completed",
        "output": [None, "string", 42, True],
    }
    turn = _parse_response(data)
    assert turn.text is None
    assert turn.tool_calls == []


# -- Fix: complete_login malformed token return --------------------------------


def test_complete_login_malformed_token_returns_error():
    """complete_login() must return ok=False when _store_tokens returns False."""
    _clean_pending()
    secrets = SecretStore()
    _pending_logins["state_mal"] = {
        "verifier": "abc",
        "created": time.time(),
        "redirect_uri": "http://localhost/callback",
    }

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"expires_in": 3600}  # no access_token → _store_tokens returns False

    with patch("coworker.providers.codex_auth.httpx.post", return_value=mock_resp):
        result = complete_login(secrets, code="c", state="state_mal", redirect_uri="http://localhost/callback")

    assert result["ok"] is False
    assert "malformed" in result["error"].lower()


# -- Fix: expires_in validation ------------------------------------------------


def test_store_tokens_implausible_expires_in():
    """expires_in < 60 must be replaced with default 3600."""
    secrets = SecretStore()

    # expires_in = 0 (immediately expired)
    _store_tokens(secrets, {
        "access_token": "tok_zero",
        "expires_in": 0,
    })
    profile = secrets.get("provider:openai-codex")
    expected = time.time() + 3600 - _CLOCK_SKEW_SECONDS
    assert abs(profile["expires"] - expected) < 2, "expires_in=0 should use 3600 default"

    # expires_in = 1
    _store_tokens(secrets, {
        "access_token": "tok_one",
        "expires_in": 1,
    })
    profile = secrets.get("provider:openai-codex")
    expected = time.time() + 3600 - _CLOCK_SKEW_SECONDS
    assert abs(profile["expires"] - expected) < 2, "expires_in=1 should use 3600 default"

    # expires_in = 59 (still below 60 threshold)
    _store_tokens(secrets, {
        "access_token": "tok_59",
        "expires_in": 59,
    })
    profile = secrets.get("provider:openai-codex")
    expected = time.time() + 3600 - _CLOCK_SKEW_SECONDS
    assert abs(profile["expires"] - expected) < 2, "expires_in=59 should use 3600 default"

    # expires_in = 60 (exactly at threshold — should be accepted)
    _store_tokens(secrets, {
        "access_token": "tok_60",
        "expires_in": 60,
    })
    profile = secrets.get("provider:openai-codex")
    expected = time.time() + 60 - _CLOCK_SKEW_SECONDS
    assert abs(profile["expires"] - expected) < 5, "expires_in=60 should be accepted as-is"


# -- Fix: expired OAuth status -------------------------------------------------


def test_auth_status_signed_in():
    """status() returns signed_in when token is fresh."""
    secrets = SecretStore()
    _store_tokens(secrets, {
        "access_token": "tok_fresh",
        "expires_in": 3600,
    })
    st = status(secrets)
    assert st["signed_in"] is True
    assert st["status"] == "signed_in"
    assert st["expired"] is False


def test_auth_status_expired_with_refresh_token():
    """status() returns expired when token is past expiry but refresh_token exists."""
    secrets = SecretStore()
    _store_tokens(secrets, {
        "access_token": "tok_exp",
        "refresh_token": "ref_abc",
        "expires_in": 0,
    })
    # Manually set expires to the past
    profile = secrets.get("provider:openai-codex")
    profile["expires"] = time.time() - 60
    secrets.put("provider:openai-codex", profile)

    st = status(secrets)
    assert st["signed_in"] is True  # backward-compat: still truthy
    assert st["status"] == "expired"
    assert st["expired"] is True


def test_auth_status_refresh_failed():
    """status() returns refresh_failed when token is expired and no refresh_token."""
    secrets = SecretStore()
    _store_tokens(secrets, {
        "access_token": "tok_noref",
        "expires_in": 0,  # no refresh_token
    })
    profile = secrets.get("provider:openai-codex")
    profile["expires"] = time.time() - 60
    secrets.put("provider:openai-codex", profile)

    st = status(secrets)
    assert st["signed_in"] is True  # backward-compat: still truthy
    assert st["status"] == "refresh_failed"
    assert st["expired"] is True


def test_auth_status_signed_out_status():
    """status() returns status=signed_out when no access_token."""
    secrets = SecretStore()
    st = status(secrets)
    assert st["signed_in"] is False
    assert st["status"] == "signed_out"
    assert st["expired"] is False


# -- call_id response parsing tests -------------------------------------------

def test_parse_response_uses_call_id_when_available():
    from coworker.providers.codex_provider import _parse_response
    data = {
        "id": "resp_1",
        "status": "completed",
        "output": [
            {
                "type": "function_call",
                "id": "item_42",
                "call_id": "call_99",
                "name": "read_file",
                "arguments": '{"path": "test.txt"}',
                "status": "completed",
            }
        ],
    }
    turn = _parse_response(data)
    assert turn.tool_calls[0].id == "call_99"


def test_parse_response_falls_back_to_id():
    from coworker.providers.codex_provider import _parse_response
    data = {
        "id": "resp_1",
        "status": "completed",
        "output": [
            {
                "type": "function_call",
                "id": "item_42",
                "name": "read_file",
                "arguments": '{"path": "test.txt"}',
                "status": "completed",
            }
        ],
    }
    turn = _parse_response(data)
    assert turn.tool_calls[0].id == "item_42"


# -- Fix: malformed response field safety (Round 12) ---------------------------


def test_parse_response_null_content():
    """output=[{"type":"message","content":null}] must not crash."""
    data = {"id": "r", "status": "completed", "output": [{"type": "message", "content": None}]}
    turn = _parse_response(data)
    assert turn.text is None
    assert turn.tool_calls == []


def test_parse_response_null_name():
    """output=[{"type":"function_call","name":null}] must not crash."""
    data = {"id": "r", "status": "completed", "output": [{"type": "function_call", "id": "fc_1", "name": None, "arguments": "{}"}]}
    turn = _parse_response(data)
    assert len(turn.tool_calls) == 1
    assert turn.tool_calls[0].name == ""
    assert turn.tool_calls[0].arguments == {}


def test_parse_response_null_arguments():
    """output=[{"type":"function_call","arguments":null}] must not crash."""
    data = {"id": "r", "status": "completed", "output": [{"type": "function_call", "id": "fc_1", "name": "t", "arguments": None}]}
    turn = _parse_response(data)
    assert len(turn.tool_calls) == 1
    assert turn.tool_calls[0].arguments == {}


def test_parse_response_content_not_list():
    """content=string (not list) must be treated as empty list."""
    data = {"id": "r", "status": "completed", "output": [{"type": "message", "content": "not_a_list"}]}
    turn = _parse_response(data)
    assert turn.text is None


def test_parse_response_reasoning_summary_not_list():
    """reasoning summary field that is not a list must not crash."""
    data = {
        "id": "r",
        "status": "completed",
        "output": [{"type": "message", "content": [{"type": "reasoning", "summary": "not_a_list"}]}],
    }
    turn = _parse_response(data)
    assert turn.reasoning is None


def test_parse_response_reasoning_summary_entry_not_dict():
    """summary list entry that is not a dict must be skipped."""
    data = {
        "id": "r",
        "status": "completed",
        "output": [{"type": "message", "content": [{"type": "reasoning", "summary": [None, "string", 42]}]}],
    }
    turn = _parse_response(data)
    assert turn.reasoning is None


def test_parse_response_text_not_string():
    """text field that is not a string must be treated as empty string."""
    data = {
        "id": "r",
        "status": "completed",
        "output": [
            {
                "type": "message",
                "content": [
                    {"type": "output_text", "text": None},
                    {"type": "output_text", "text": 42},
                    {"type": "output_text", "text": "valid"},
                ],
            }
        ],
    }
    turn = _parse_response(data)
    assert turn.text == "valid"


def test_parse_stream_non_dict_event():
    """SSE event that parses to non-dict (list, string) must be safely skipped."""
    lines = [
        "data: [1, 2, 3]\n",
        "data: \"string_event\"\n",
        "data: 42\n",
        _sse_line({"type": "response.output_text.delta", "delta": "hello"}),
        _sse_line({"type": "response.completed", "status": "completed"}),
        "data: [DONE]\n",
    ]
    chunks = list(_parse_stream(iter(lines)))
    final = chunks[-1]
    assert final.turn is not None
    assert final.turn.text == "hello"


def test_parse_stream_event_type_not_string():
    """SSE event with type=None or type=non-string must be safely skipped."""
    lines = [
        _sse_line({"type": None, "delta": "should_skip"}),
        _sse_line({"type": 42, "delta": "should_skip"}),
        _sse_line({"type": [], "delta": "should_skip"}),
        _sse_line({"type": "response.output_text.delta", "delta": "works"}),
        _sse_line({"type": "response.completed", "status": "completed"}),
        "data: [DONE]\n",
    ]
    chunks = list(_parse_stream(iter(lines)))
    final = chunks[-1]
    assert final.turn is not None
    assert final.turn.text == "works"


# -- Fix: refresh_failed status (Round 12) -------------------------------------


def test_refresh_failure_sets_refresh_failed_flag():
    """access_token() must persist refresh_failed=True when refresh HTTP fails."""
    secrets = SecretStore()
    _store_tokens(secrets, {
        "access_token": "old_token",
        "refresh_token": "ref_xyz",
        "expires_in": 0,
    })
    profile = secrets.get("provider:openai-codex")
    profile["expires"] = time.time() - 10
    secrets.put("provider:openai-codex", profile)

    # Refresh returns 400
    mock_resp = MagicMock()
    mock_resp.status_code = 400

    with patch("coworker.providers.codex_auth.httpx.post", return_value=mock_resp):
        token = access_token(secrets)

    assert token is None
    # refresh_failed flag must be set in the profile
    profile = secrets.get("provider:openai-codex")
    assert profile.get("refresh_failed") is True


def test_refresh_success_clears_refresh_failed_flag():
    """Successful refresh must clear a previously set refresh_failed flag."""
    secrets = SecretStore()
    _store_tokens(secrets, {
        "access_token": "old_token",
        "refresh_token": "ref_xyz",
        "expires_in": 0,
    })
    profile = secrets.get("provider:openai-codex")
    profile["expires"] = time.time() - 10
    profile["refresh_failed"] = True  # pre-set the failed flag
    secrets.put("provider:openai-codex", profile)

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"access_token": "new_token", "expires_in": 3600}

    with patch("coworker.providers.codex_auth.httpx.post", return_value=mock_resp):
        token = access_token(secrets)

    assert token == "new_token"
    profile = secrets.get("provider:openai-codex")
    assert profile.get("refresh_failed") is False


def test_status_refresh_failed_after_refresh_http_failure():
    """status() must return refresh_failed when refresh HTTP failed."""
    secrets = SecretStore()
    _store_tokens(secrets, {
        "access_token": "old_token",
        "refresh_token": "ref_xyz",
        "expires_in": 0,
    })
    profile = secrets.get("provider:openai-codex")
    profile["expires"] = time.time() - 10
    secrets.put("provider:openai-codex", profile)

    # Trigger a refresh that fails
    mock_resp = MagicMock()
    mock_resp.status_code = 500

    with patch("coworker.providers.codex_auth.httpx.post", return_value=mock_resp):
        access_token(secrets)  # returns None, sets refresh_failed

    st = status(secrets)
    assert st["status"] == "refresh_failed"
    assert st["expired"] is True


def test_status_expired_when_refresh_not_yet_failed():
    """status() must return expired when refresh_token exists but hasn't failed yet."""
    secrets = SecretStore()
    _store_tokens(secrets, {
        "access_token": "tok_exp",
        "refresh_token": "ref_abc",
        "expires_in": 0,
    })
    profile = secrets.get("provider:openai-codex")
    profile["expires"] = time.time() - 60
    # Ensure no refresh_failed flag
    profile.pop("refresh_failed", None)
    secrets.put("provider:openai-codex", profile)

    st = status(secrets)
    assert st["status"] == "expired"
    assert st["expired"] is True


# -- Integration: complete token lifecycle (Round 12) ---------------------------


def test_complete_token_lifecycle():
    """store -> clear -> refresh -> status: full lifecycle must work end-to-end."""
    secrets = SecretStore()

    # 1. Store tokens
    _store_tokens(secrets, {
        "access_token": "tok_life",
        "refresh_token": "ref_life",
        "expires_in": 3600,
    })
    st = status(secrets)
    assert st["status"] == "signed_in"
    assert st["signed_in"] is True
    assert st["expired"] is False

    # 2. Clear token (simulate 401 or force refresh on next access_token call)
    clear_token(secrets)
    profile = secrets.get("provider:openai-codex")
    assert profile["expires"] == 0.0

    # access_token before refresh still returns old token because
    # expires=0 triggers refresh path which needs mock. Verify it tries.
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"access_token": "refreshed_life", "expires_in": 3600}

    with patch("coworker.providers.codex_auth.httpx.post", return_value=mock_resp):
        token = access_token(secrets)

    # 3. Token should be refreshed
    assert token == "refreshed_life"
    st = status(secrets)
    assert st["status"] == "signed_in"
    assert st["signed_in"] is True

    # 4. Logout
    logout(secrets)
    st = status(secrets)
    assert st["status"] == "signed_out"
    assert st["signed_in"] is False


# -- Integration: provider route has oauth: true (Round 12) ----------------------


def test_get_providers_includes_oauth_flag(tmp_path, monkeypatch):
    """get_providers() must include oauth: true for openai-codex."""
    monkeypatch.setenv("COWORKER_STATE_DIR", str(tmp_path / "state"))
    from coworker.server.manager import SessionManager

    mgr = SessionManager(data_dir=tmp_path)
    provs = {p["name"]: p for p in mgr.get_providers()}
    assert "openai-codex" in provs
    assert provs["openai-codex"]["oauth"] is True
    # Other providers must not have oauth: true
    for name, p in provs.items():
        if name != "openai-codex":
            assert p.get("oauth") is False, f"{name} should have oauth=False"


def test_provider_configured_openai_codex(tmp_path, monkeypatch):
    """_provider_configured('openai-codex') must reflect signed_in status."""
    monkeypatch.setenv("COWORKER_STATE_DIR", str(tmp_path / "state"))
    from coworker.server.manager import SessionManager

    mgr = SessionManager(data_dir=tmp_path)

    # Not signed in -> not configured
    assert mgr._provider_configured("openai-codex") is False

    # Sign in
    _store_tokens(mgr.secrets, {
        "access_token": "tok_cfg",
        "expires_in": 3600,
    })
    assert mgr._provider_configured("openai-codex") is True

    # Logout -> not configured
    logout(mgr.secrets)
    assert mgr._provider_configured("openai-codex") is False


def test_codex_descriptor_and_build_are_isolated_from_openai(tmp_path):
    from coworker.providers.registry import build_provider_client, get_descriptor
    from coworker.secrets import SecretStore

    secrets = SecretStore(tmp_path / "secrets.json")
    codex = get_descriptor("openai-codex")
    openai = get_descriptor("openai")
    assert codex is not None and codex.needs_key is False
    assert codex.name == "openai-codex"
    assert codex.recommended_model
    assert "OAuth" in codex.title
    assert openai is not None and openai.needs_key is True

    secrets.put("provider:openai", {"api_key": "ordinary-key"})
    codex_provider = build_provider_client("openai-codex", {}, secrets)
    openai_provider = build_provider_client("openai", {"api_key": "ordinary-key"}, secrets)
    assert isinstance(codex_provider, CodexProvider)
    assert not isinstance(openai_provider, CodexProvider)

# -- function_call_arguments.done with arguments field (Round 1 fix) ------------


def test_stream_function_call_arguments_done_carries_complete_args():
    """The .done event may supply the complete arguments as a JSON string
    even when no delta events preceded it (e.g. small/fast tool calls)."""
    lines = [
        _sse_line({
            "type": "response.function_call_arguments.done",
            "item_id": "fc_small",
            "name": "quick_tool",
            "arguments": '{"key": "value"}',
        }),
        _sse_line({"type": "response.completed", "status": "completed"}),
        "data: [DONE]\n",
    ]
    chunks = list(_parse_stream(iter(lines)))
    final = chunks[-1]
    assert final.turn is not None
    assert len(final.turn.tool_calls) == 1
    assert final.turn.tool_calls[0].name == "quick_tool"
    assert final.turn.tool_calls[0].arguments == {"key": "value"}


def test_stream_function_call_arguments_done_no_overwrite_accumulated():
    """When delta events already accumulated args, .done with arguments field
    sets the same complete value (delta accumulation + .done arguments match)."""
    lines = [
        _sse_line({"type": "response.function_call_arguments.delta", "item_id": "fc_d", "delta": '{"a":'}),
        _sse_line({"type": "response.function_call_arguments.delta", "item_id": "fc_d", "delta": ' "b"}'}),
        _sse_line({
            "type": "response.function_call_arguments.done",
            "item_id": "fc_d",
            "name": "my_tool",
            "arguments": '{"a": "b"}',
        }),
        _sse_line({"type": "response.completed", "status": "completed"}),
        "data: [DONE]\n",
    ]
    chunks = list(_parse_stream(iter(lines)))
    final = chunks[-1]
    assert final.turn is not None
    assert len(final.turn.tool_calls) == 1
    assert final.turn.tool_calls[0].name == "my_tool"
    assert final.turn.tool_calls[0].arguments == {"a": "b"}


# -- _safe_float tests (Round 1 fix) -------------------------------------------


def test_safe_float_numeric():
    from coworker.providers.codex_auth import _safe_float
    assert _safe_float(123.45) == 123.45
    assert _safe_float(0) == 0.0
    assert _safe_float(42) == 42.0


def test_safe_float_none():
    from coworker.providers.codex_auth import _safe_float
    assert _safe_float(None) == 0.0


def test_safe_float_non_numeric():
    from coworker.providers.codex_auth import _safe_float
    assert _safe_float("not_a_number") == 0.0
    assert _safe_float({}) == 0.0
    assert _safe_float([]) == 0.0


def test_safe_float_custom_default():
    from coworker.providers.codex_auth import _safe_float
    assert _safe_float(None, default=-1.0) == -1.0
    assert _safe_float("bad", default=42.0) == 42.0


# -- shared config constants (Round 1 fix) -------------------------------------


def test_codex_config_constants():
    """Shared config constants must be importable and internally consistent."""
    from coworker.providers.codex_config import (
        CODEX_AUDIENCE,
        CODEX_AUTH_DOMAIN,
        CODEX_AUTHORIZE_URL,
        CODEX_CLIENT_ID,
        CODEX_RESPONSES_ENDPOINT,
        CODEX_SCOPES,
        CODEX_TOKEN_URL,
    )
    assert CODEX_AUDIENCE == "https://api.openai.com/v1"
    assert CODEX_RESPONSES_ENDPOINT == f"{CODEX_AUDIENCE}/responses"
    assert CODEX_AUTH_DOMAIN == "auth.openai.com"
    assert CODEX_SCOPES == "openid profile email offline_access model.request"
    assert CODEX_TOKEN_URL == f"https://{CODEX_AUTH_DOMAIN}/oauth/token"
    assert CODEX_AUTHORIZE_URL == f"https://{CODEX_AUTH_DOMAIN}/authorize"
    assert CODEX_CLIENT_ID == "coderd"


# -- malformed .done event diagnostics (P1 Round 2) ----------------------------


def test_stream_function_call_arguments_done_empty_arguments():
    """.done with empty arguments must produce a tool call with parse_error set."""
    lines = [
        _sse_line({"type": "response.function_call_arguments.done", "item_id": "fc_empty", "name": "empty_tool", "arguments": ""}),
        _sse_line({"type": "response.completed", "status": "completed"}),
        "data: [DONE]\n",
    ]
    chunks = list(_parse_stream(iter(lines)))
    final = chunks[-1]
    assert final.turn is not None
    assert len(final.turn.tool_calls) == 1, "empty .done must still produce a tool call"
    tc = final.turn.tool_calls[0]
    assert tc.name == "empty_tool"
    assert tc.parsed_error is not None
    assert "empty or missing arguments" in tc.parsed_error


def test_stream_function_call_arguments_done_missing_arguments():
    """.done with missing arguments key must produce a tool call with parse_error."""
    lines = [
        _sse_line({"type": "response.function_call_arguments.done", "item_id": "fc_noargs", "name": "noargs_tool"}),
        _sse_line({"type": "response.completed", "status": "completed"}),
        "data: [DONE]\n",
    ]
    chunks = list(_parse_stream(iter(lines)))
    final = chunks[-1]
    assert final.turn is not None
    assert len(final.turn.tool_calls) == 1, "missing-args .done must still produce a tool call"
    tc = final.turn.tool_calls[0]
    assert tc.name == "noargs_tool"
    assert tc.parsed_error is not None
    assert "empty or missing arguments" in tc.parsed_error


def test_stream_function_call_partial_delta_without_done():
    """Deltas without a trailing .done must still produce the accumulated tool call."""
    lines = [
        _sse_line({"type": "response.function_call_arguments.delta", "item_id": "fc_partial", "delta": '{"key": "val"}'}),
        _sse_line({"type": "response.completed", "status": "completed"}),
        "data: [DONE]\n",
    ]
    chunks = list(_parse_stream(iter(lines)))
    final = chunks[-1]
    assert final.turn is not None
    assert len(final.turn.tool_calls) == 1
    tc = final.turn.tool_calls[0]
    assert tc.arguments == {"key": "val"}


# -- TurnEngine Codex tool-loop integration (P2 Round 2) -----------------------


def test_codex_tool_loop_via_websocket(tmp_path, monkeypatch):
    """Model tool call → permission → tool execution → tool result → final answer
    via Codex provider + TurnEngine path, mocked Responses backend returning
    tool call + text sequence via SSE streaming.

    Uses the same WebSocket integration pattern as test_ws_approval_round_trip
    but with a real CodexProvider (not ScriptedProvider), proving the full
    Responses API + TurnEngine tool-loop path works end-to-end."""
    from fastapi.testclient import TestClient
    from coworker.server import SessionManager, create_app

    # Build SSE content for two streaming rounds.
    # Round 1: model requests a tool call.
    # NOTE: the arguments JSON is pre-built (not escaped inside the f-string) so
    # this file stays valid on Python < 3.12 (backslashes are banned inside
    # f-string expressions there).
    fc_args = '{"path": "greeting.txt", "content": "hello from Codex"}'
    round1_sse = "".join([
        f"data: {json.dumps({'type': 'response.output_item.added', 'output_index': 0, 'item': {'type': 'function_call', 'id': 'fc_1', 'call_id': 'call_wf', 'name': 'write_file'}})}\n",
        f"data: {json.dumps({'type': 'response.function_call_arguments.delta', 'item_id': 'fc_1', 'output_index': 0, 'delta': fc_args})}\n",
        f"data: {json.dumps({'type': 'response.function_call_arguments.done', 'item_id': 'fc_1', 'name': 'write_file', 'arguments': fc_args})}\n",
        f"data: {json.dumps({'type': 'response.output_item.done', 'output_index': 0, 'item': {'type': 'function_call', 'id': 'fc_1', 'call_id': 'call_wf', 'name': 'write_file'}})}\n",
        f"data: {json.dumps({'type': 'response.completed', 'status': 'completed'})}\n",
        "data: [DONE]\n",
    ])
    # Round 2: model responds with final text answer.
    round2_sse = "".join([
        f"data: {json.dumps({'type': 'response.output_text.delta', 'delta': 'Created greeting.txt with the content.'})}\n",
        f"data: {json.dumps({'type': 'response.completed', 'status': 'completed'})}\n",
        "data: [DONE]\n",
    ])

    contents = [round1_sse.encode(), round2_sse.encode()]
    stream_index = [0]
    request_bodies: list[dict[str, Any]] = []

    class _FakeResponseContext:
        """Mimics httpx.Response as a context manager for client.stream()."""
        def __init__(self, content):
            self._content = content
        def __enter__(self):
            return httpx.Response(200, content=self._content)
        def __exit__(self, *args):
            pass

    class _FakeClient:
        """Mimics httpx.Client as a context manager."""
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def stream(self, *args, **kwargs):
            i = stream_index[0]
            stream_index[0] += 1
            request_bodies.append(json.loads(json.dumps(kwargs["json"])))
            return _FakeResponseContext(contents[i])

    token = "mock_codex_oauth_token"
    provider = CodexProvider(
        token_resolver=lambda: token,
        default_model="chatgpt-4o",
    )
    mgr = SessionManager(workspace=tmp_path, provider=provider)
    client = TestClient(create_app(mgr))

    # Override httpx.Client in the codex_provider module to avoid real HTTP calls.
    with patch("coworker.providers.codex_provider.httpx.Client", return_value=_FakeClient()):
        with client.websocket_connect("/ws/session/codex-tool?agent=cowork") as ws:
            ready = ws.receive_json()
            assert ready["type"] == "ready"
            # The session's actual model (config/prefs dependent) — the exact
            # model the first request body must carry.
            expected_model = ready["data"]["model"]
            ws.send_json({"type": "user_message", "text": "write greeting.txt"})

            # Drain events: permission_required → approve → tool_finished → turn_done
            events: list[dict] = []
            while True:
                ev = ws.receive_json()
                events.append(ev)
                if ev["type"] == "permission_required":
                    # Round 5 regression: answer IMMEDIATELY — the engine broadcasts
                    # PERMISSION_REQUIRED *before* the app parks the approval item,
                    # so this decision lands in the broadcast→park race window. It
                    # used to be dropped against an empty pending list, hanging the
                    # turn forever; the server now holds it and applies it the moment
                    # the item exists.
                    ws.send_json({
                        "type": "approval",
                        "prompt_id": ev.get("data", {}).get("prompt_id"),
                        "decision": "once",
                    })
                if ev["type"] == "turn_done":
                    break

    event_types = [e["type"] for e in events]
    errors = [e for e in events if e["type"] == "error"]
    lifecycle = ["permission_required", "tool_finished", "assistant_message", "turn_done"]
    # The first assistant_message is the persisted tool proposal; require the
    # final assistant message, which follows tool_finished.
    positions = [event_types.index("permission_required"), event_types.index("tool_finished"), event_types.index("assistant_message", event_types.index("tool_finished")), event_types.index("turn_done")]
    assert positions == sorted(positions), f"unexpected lifecycle order: {event_types}"
    assert not errors, f"unexpected websocket errors: {errors}"
    assert stream_index[0] == 2

    # Assert final assistant answer text matches the fake backend.
    final_assistant = [e for e in events if e["type"] == "assistant_message"][-1]
    assert final_assistant.get("data", {}).get("text") == "Created greeting.txt with the content.", (
        f"Expected final answer 'Created greeting.txt with the content.', "
        f"got: {final_assistant}"
    )

    # Verify the first request (initial prompt) carries the user input exactly:
    # exactly one input item — the user message — with a single input_text part.
    # The engine appends an ephemeral <system-context> block (workspace roots)
    # whose text is environment-dependent, so the text is pinned by prefix/suffix
    # while the item structure is asserted exactly.
    req0 = request_bodies[0]
    # EXACT request-body structure for request 0 (Round-3 finding: the old
    # assertions were partially tautological — the message content was compared
    # to itself). `model` is pinned to the session's actual model (from the
    # ready event) and the ephemeral `<system-context>` text is environment-
    # dependent (workspace roots), so that text is pinned by prefix/suffix;
    # every other field is compared exactly, with no self-referential checks.
    assert req0["stream"] is True, f"stream must be exactly True: {req0.get('stream')!r}"
    assert req0["model"] == expected_model, (
        f"first request must carry the session model, got {req0['model']!r} "
        f"expected {expected_model!r}"
    )
    assert set(req0) == {"input", "instructions", "model", "stream", "tools"}, (
        f"first request must carry exactly input/instructions/model/stream/tools, "
        f"got keys: {sorted(req0)}"
    )
    assert isinstance(req0["instructions"], str) and req0["instructions"], (
        "first request must carry the agent instructions as a non-empty string"
    )
    assert isinstance(req0["input"], list)
    assert len(req0["input"]) == 1, (
        f"first request must carry exactly one input item, got {len(req0['input'])}: "
        f"{req0['input']!r}"
    )
    first_msg = req0["input"][0]
    assert first_msg["type"] == "message"
    assert first_msg["role"] == "user"
    assert list(first_msg) == ["type", "role", "content"], (
        f"user message must carry exactly type/role/content: {first_msg!r}"
    )
    content = first_msg["content"]
    assert isinstance(content, list) and len(content) == 1, (
        f"user message must carry exactly one content part: {content!r}"
    )
    part = content[0]
    assert part["type"] == "input_text"
    assert list(part) == ["type", "text"], (
        f"content part must carry exactly type/text: {part!r}"
    )
    assert isinstance(part["text"], str)
    assert part["text"].startswith("write greeting.txt"), (
        f"user text must start with the prompt: {part['text']!r}"
    )
    assert part["text"].endswith("</system-context>"), (
        f"user text must carry the system-context block: {part['text']!r}"
    )
    # The tools field must be present for the tool-loop path.
    assert isinstance(req0["tools"], list) and req0["tools"], (
        "First request tools field must be a non-empty list"
    )

    # The second request (round 2, after the tool result) must carry EXACTLY
    # three input items, in order: the identical user message (same object the
    # first request sent), the assistant's function_call, and the tool's
    # function_call_output — with exact types, call_ids, names, arguments, and
    # exact tool-result content.
    req1 = request_bodies[1]
    assert req1.get("stream") is True
    assert len(req1["input"]) == 3, (
        f"round-2 request must carry exactly 3 input items, got {len(req1['input'])}: "
        f"{req1['input']!r}"
    )
    # The user message must be passed through byte-for-byte identical to round 1.
    assert req1["input"][0] == first_msg, (
        f"user message changed between rounds: {req1['input'][0]!r} != {first_msg!r}"
    )
    assert req1["input"][1] == {
        "type": "function_call",
        "id": "call_wf",
        "call_id": "call_wf",
        "name": "write_file",
        "arguments": '{"path": "greeting.txt", "content": "hello from Codex"}',
        "status": "completed",
    }, f"unexpected round-2 function_call item: {req1['input'][1]!r}"
    assert req1["input"][2] == {
        "type": "function_call_output",
        "call_id": "call_wf",
        "output": "greeting.txt",
    }, f"unexpected round-2 function_call_output item: {req1['input'][2]!r}"
    # Verify the tool result was written to the workspace
    assert (tmp_path / "greeting.txt").exists(), (
        f"greeting.txt not found in {tmp_path}. Events: {event_types}, Stream calls: {stream_index[0]}, Errors: {errors}"
    )
    assert (tmp_path / "greeting.txt").read_text() == "hello from Codex"


# -- config env override tests -------------------------------------------------


def test_codex_config_env_overrides_subprocess():
    """codex_config.py reads OAuth/Responses defaults from environment variables.

    Because the module is imported by other provider modules at import time, the
    only reliable way to test the env-gated defaults is in a fresh subprocess.
    """
    import subprocess
    import sys

    script = """
import os

expected = {
    "CODEX_AUDIENCE": os.environ.get("CODEX_AUDIENCE", ""),
    "CODEX_AUTH_DOMAIN": os.environ.get("CODEX_AUTH_DOMAIN", ""),
    "CODEX_SCOPES": os.environ.get("CODEX_SCOPES", ""),
    "CODEX_CLIENT_ID": os.environ.get("CODEX_CLIENT_ID", ""),
    "CODEX_EXPERIMENTAL": os.environ.get("CODEX_EXPERIMENTAL", ""),
}

from coworker.providers import codex_config as cfg

print("audience", cfg.CODEX_AUDIENCE)
print("endpoint", cfg.CODEX_RESPONSES_ENDPOINT)
print("domain", cfg.CODEX_AUTH_DOMAIN)
print("token_url", cfg.CODEX_TOKEN_URL)
print("authorize_url", cfg.CODEX_AUTHORIZE_URL)
print("scopes", cfg.CODEX_SCOPES)
print("client_id", cfg.CODEX_CLIENT_ID)
print("experimental", cfg.CODEX_EXPERIMENTAL)

# Custom env values should be reflected in the constants.
assert cfg.CODEX_AUDIENCE == expected["CODEX_AUDIENCE"]
assert cfg.CODEX_RESPONSES_ENDPOINT == expected["CODEX_AUDIENCE"] + "/responses"
assert cfg.CODEX_AUTH_DOMAIN == expected["CODEX_AUTH_DOMAIN"]
assert cfg.CODEX_TOKEN_URL == "https://" + expected["CODEX_AUTH_DOMAIN"] + "/oauth/token"
assert cfg.CODEX_AUTHORIZE_URL == "https://" + expected["CODEX_AUTH_DOMAIN"] + "/authorize"
assert cfg.CODEX_SCOPES == expected["CODEX_SCOPES"]
assert cfg.CODEX_CLIENT_ID == expected["CODEX_CLIENT_ID"]
assert cfg.CODEX_EXPERIMENTAL is False
"""

    env = os.environ.copy()
    env.update(
        {
            "CODEX_AUDIENCE": "https://custom.example.com/v1",
            "CODEX_AUTH_DOMAIN": "auth.custom.example.com",
            "CODEX_SCOPES": "openid email",
            "CODEX_CLIENT_ID": "custom-client",
            "CODEX_EXPERIMENTAL": "0",
        }
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(
            "codex_config env override subprocess failed:\n" + result.stdout + "\n" + result.stderr
        )


def test_codex_config_defaults_subprocess():
    """Default values must match the documented fallback constants."""
    import subprocess
    import sys

    script = """
from coworker.providers import codex_config as cfg
assert cfg.CODEX_CLIENT_ID == "coderd"
assert cfg.CODEX_AUDIENCE == "https://api.openai.com/v1"
assert cfg.CODEX_AUTH_DOMAIN == "auth.openai.com"
assert cfg.CODEX_SCOPES == "openid profile email offline_access model.request"
assert cfg.CODEX_RESPONSES_ENDPOINT == "https://api.openai.com/v1/responses"
assert cfg.CODEX_EXPERIMENTAL is True
"""

    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(
            "codex_config default subprocess failed:\n" + result.stdout + "\n" + result.stderr
        )
