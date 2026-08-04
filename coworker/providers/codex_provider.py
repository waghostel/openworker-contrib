"""Codex provider — OpenAI Responses API via OAuth access token.

This is a ``ProviderClient`` that talks to the OpenAI Responses API using an
OAuth access token (obtained through the PKCE flow in ``codex_auth.py``), NOT
an API key. It is NOT the same as ``OpenAIProvider`` — which uses the older
``chat.completions`` API with a static API key.

Message conversion follows OpenAI's Responses input format:
  https://platform.openai.com/docs/api-reference/responses

The engine never imports this module directly; it goes through
``ProviderRouter`` like every other provider.
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.parse
from typing import Any, Callable, Optional

import httpx

from .base import AssistantTurn, ModelCapabilities, ProviderClient, StreamChunk, ToolCall
from .capabilities import capabilities_for
from .codex_config import (CODEX_RESPONSES_ENDPOINT, CODEX_SUBSCRIPTION_ENDPOINT,
                            CODEX_SUBSCRIPTION_ORIGINATOR, CODEX_SUBSCRIPTION_PRODUCT_SKU,
                            CODEX_TRANSPORT)

logger = logging.getLogger("coworker.codex_provider")


class CodexUpstreamError(RuntimeError):
    """Safe, machine-classifiable upstream failure (without response secrets)."""

    def __init__(self, category: str, message: str) -> None:
        self.category = category
        self.code = category
        super().__init__(message)


def _notify_transport_error(
    callback: Optional[Callable[[str], None]], error: CodexUpstreamError
) -> None:
    if callback is None:
        return
    try:
        callback(error.category)
    except Exception:
        logger.error("Codex transport error status storage failed")


def _error_category(status_code: int, body: str) -> str:
    text = body.lower()
    if status_code in (401, 403) or any(x in text for x in ("invalid token", "invalid_token", "token expired", "unauthorized")):
        return "invalid_token"
    if any(x in text for x in ("quota", "rate limit", "usage limit")):
        return "quota"
    if any(x in text for x in ("entitlement", "not entitled", "model access")):
        return "entitlement"
    if any(x in text for x in ("unsupported", "not supported", "unknown parameter")):
        return "unsupported_feature"
    if any(x in text for x in ("incomplete", "incomplete_details")):
        return "incomplete"
    return "upstream"


# Common patterns to redact from upstream error messages to avoid leaking secrets.
# Each entry is a (compiled_pattern, replacement_string) tuple.
_SENSITIVE_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"Bearer\s+\S+", re.IGNORECASE), "<REDACTED>"),
    (re.compile(r"sk-[a-zA-Z0-9]{20,}", re.IGNORECASE), "<REDACTED>"),
    (re.compile(r"access_token[=:]\s*\S+", re.IGNORECASE), "<REDACTED>"),
    (re.compile(r"refresh_token[=:]\s*\S+", re.IGNORECASE), "<REDACTED>"),
    (re.compile(r"id_token[=:]\s*\S+", re.IGNORECASE), "<REDACTED>"),
    (re.compile(r"(?:code|state)[=:]\s*[^&\s]+", re.IGNORECASE), "<REDACTED>"),
    (re.compile(r"api[_-]?key[=:]\s*\S+", re.IGNORECASE), "<REDACTED>"),
    (re.compile(r"eyJ[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+"), "<REDACTED>"),
    (re.compile(r"([?&](?:code|state)=)[^&#\s]+", re.IGNORECASE), r"\1<REDACTED>"),
    # JSON format: preserve the key, redact the string value
    (
        re.compile(r'"((?:refresh_token|id_token|access_token))"\s*:\s*"[^"]*"'),
        r'"\1": "<REDACTED>"',
    ),
]


_SENSITIVE_KEYS: frozenset[str] = frozenset({
    "access_token", "refresh_token", "id_token", "authorization",
})


def _redact_json_value(value: Any) -> Any:
    """Recursively redact sensitive keys in a parsed JSON tree."""
    if isinstance(value, dict):
        return {k: "<REDACTED>" if isinstance(k, str) and k.lower() in _SENSITIVE_KEYS else _redact_json_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_json_value(item) for item in value]
    return value


def _redact_sensitive(text: str) -> str:
    """Replace sensitive patterns (tokens, keys) in a string with ``<REDACTED>``.

    Prefers structured JSON parsing when the input is valid JSON — this
    correctly handles nested objects and escaped characters that regex would
    miss.  Falls back to regex patterns for non-JSON strings.
    """
    # Try structured JSON parsing first.
    try:
        parsed = json.loads(text)
        return json.dumps(_redact_json_value(parsed))
    except (json.JSONDecodeError, TypeError, ValueError):
        pass

    # Fall back to regex patterns for non-JSON / partial-JSON strings.
    for pat, repl in _SENSITIVE_PATTERNS:
        text = pat.sub(repl, text)
    return text

# Default Responses API endpoint (from shared config).
# SECURITY: The default points to the standard OpenAI Responses API. Codex OAuth tokens
# obtained through the PKCE flow are intended for use with OpenAI's official API. The
# OAuth client, scopes, and endpoints are provisional (see codex_config.py); set
# CODEX_EXPERIMENTAL=0 only after validating the current defaults against a live account.
# If you connect to a self-hosted or third-party Codex-compatible endpoint, verify that
# it is trustworthy — OAuth tokens grant broad access to the authenticated account. The
# env vars CODEX_API_BASE / CODEX_AUDIENCE / CODEX_AUTH_DOMAIN can override defaults.
# WARNING: Pointing this to a third-party server leaks your OAuth bearer token to that
# server. Only use custom endpoints you fully trust.


def _validate_endpoint(
    url: str, *, transport: str = "responses", allowed_hosts: Optional[set[str]] = None
) -> None:
    """Validate that *url* is a safe HTTPS endpoint for sending OAuth bearer tokens.

    Raises ``ValueError`` with a descriptive message if the URL is insecure or
    malformed.  Also warns when the hostname is outside the default allowlist
    (opt-in model for custom hosts).
    """
    try:
        parsed = urllib.parse.urlparse(url)
        # Accessing ``hostname`` can itself raise for malformed bracketed IPv6
        # addresses.  Keep that parser detail (and the raw URL) out of errors.
        hostname = parsed.hostname
    except (AttributeError, TypeError, ValueError):
        raise ValueError("Codex endpoint URL is malformed") from None

    if parsed.scheme != "https":
        raise ValueError(
            f"Codex endpoint must use HTTPS; got scheme {parsed.scheme!r}"
        )
    if not hostname:
        raise ValueError("Codex endpoint URL must have a non-empty hostname")
    if parsed.username or parsed.password or "@" in parsed.netloc:
        raise ValueError("Codex endpoint URL must not contain userinfo")
    # ── Custom endpoint trust boundary ────────────────────────────────────────
    # Only api.openai.com and any host from the CODEX_API_BASE env var are in
    # the default allowlist.  Unknown hosts are rejected by default; set
    # CODEX_API_BASE to opt in.
    custom_base = os.environ.get(
        "CODEX_SUBSCRIPTION_ENDPOINT" if transport == "subscription" else "CODEX_API_BASE",
        "",
    )
    _ALLOWED_HOSTS: set[str] = set()
    if transport != "subscription":
        _ALLOWED_HOSTS.add("api.openai.com")
    if allowed_hosts:
        _ALLOWED_HOSTS.update(allowed_hosts)
    if custom_base:
        try:
            custom_parsed = urllib.parse.urlparse(custom_base)
            if custom_parsed.hostname:
                _ALLOWED_HOSTS.add(custom_parsed.hostname)
        except Exception:
            pass
    if hostname not in _ALLOWED_HOSTS:
        raise ValueError(
            f"Untrusted endpoint host: {hostname!r}. "
            f"Set the explicit {('CODEX_SUBSCRIPTION_ENDPOINT' if transport == 'subscription' else 'CODEX_API_BASE')} env var to opt in. "
            f"Allowed hosts: {sorted(_ALLOWED_HOSTS)}"
        )
_DEFAULT_HTTP_TIMEOUT = 120

_settings_whitelist = {
    "temperature",
    "top_p",
    "top_k",
    "max_output_tokens",
    "stop",
    "frequency_penalty",
    "presence_penalty",
    "seed",
}

# Chat Completions → Responses API param aliases
_settings_aliases: dict[str, str] = {
    "max_tokens": "max_output_tokens",
}


def _codex_settings(settings: dict[str, Any]) -> dict[str, Any]:
    """Apply aliases and filter to whitelist."""
    resolved: dict[str, Any] = {}
    for k, v in settings.items():
        key = _settings_aliases.get(k, k)
        if key in _settings_whitelist:
            resolved[key] = v
    return resolved


class CodexProvider(ProviderClient):
    """Responses-API-based provider for OAuth-authenticated Codex models.

    ``token_resolver`` is a zero-arg callable returning a valid OAuth access
    token (or None). It is called on every ``complete()`` / ``stream()`` so
    a near-expiry refresh happens automatically.
    """

    def __init__(
        self,
        token_resolver: Callable[[], Any],
        *,
        default_model: str = "chatgpt-4o",
        base_url: str = CODEX_RESPONSES_ENDPOINT,
        codex_clear_token: Optional[Callable[[], None]] = None,
        on_transport_success: Optional[Callable[..., None]] = None,
        on_transport_error: Optional[Callable[[str], None]] = None,
        transport: str = CODEX_TRANSPORT,
        account_id: Optional[str] = None,
        account_id_resolver: Optional[Callable[[], Optional[str]]] = None,
        allowed_base_hosts: Optional[set[str]] = None,
        subscription_endpoint: Optional[str] = None,
        subscription_originator: str = CODEX_SUBSCRIPTION_ORIGINATOR,
    ) -> None:
        self._token_resolver = token_resolver
        self.default_model = default_model
        self._base_url = base_url.rstrip("/")
        self._transport = transport.lower()
        self._account_id = account_id
        self._account_id_resolver = account_id_resolver
        self._subscription_endpoint = (subscription_endpoint or CODEX_SUBSCRIPTION_ENDPOINT).rstrip("/")
        self._subscription_originator = subscription_originator
        # Security: require HTTPS to avoid leaking OAuth tokens over plaintext.
        _validate_endpoint(self._base_url, allowed_hosts=allowed_base_hosts)
        if self._transport == "subscription":
            explicit_host = None
            if subscription_endpoint is not None:
                explicit_host = urllib.parse.urlparse(self._subscription_endpoint).hostname
            default_subscription = (
                subscription_endpoint is None
                and not os.environ.get("CODEX_SUBSCRIPTION_ENDPOINT", "").strip()
            )
            _validate_endpoint(
                self._subscription_endpoint,
                transport="subscription",
                allowed_hosts=(
                    {"chatgpt.com"}
                    if default_subscription
                    else ({explicit_host} if explicit_host else None)
                ),
            )
        # Optional callable to force-clear the stored token expiry so the next
        # resolve triggers a refresh. Used internally for 401 retry.
        self._codex_clear_token = codex_clear_token or (lambda: None)
        self._on_transport_success: Callable[..., None] = (
            on_transport_success or (lambda _model, _revision=None: None)
        )
        self._on_transport_error = on_transport_error

    def _resolve_credentials(self) -> tuple[str, int, Optional[str]]:
        resolved = self._token_resolver()
        revision = 0
        identity: Optional[str] = None
        token = resolved
        if isinstance(resolved, tuple):
            token = resolved[0]
            if len(resolved) > 1:
                revision = resolved[1]
            if len(resolved) > 2:
                identity = resolved[2]
        if not token:
            raise RuntimeError(
                "Codex OAuth token unavailable — sign in to a ChatGPT/Codex account "
                "in Settings → Models."
            )
        return token, int(revision or 0), identity

    def _resolve_token(self) -> str:
        return self._resolve_credentials()[0]

    def _headers(self, token: Optional[str] = None) -> dict[str, str]:
        if token is None:
            token = self._resolve_token()
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        if self._transport == "subscription":
            headers["Originator"] = self._subscription_originator
            headers["OAI-Product-Sku"] = CODEX_SUBSCRIPTION_PRODUCT_SKU
            account_id = self._account_id_resolver() if self._account_id_resolver else self._account_id
            if account_id:
                headers["ChatGPT-Account-Id"] = account_id
        return headers

    def _endpoint(self) -> str:
        return self._subscription_endpoint if self._transport == "subscription" else self._base_url

    def _transport_succeeded(
        self, model: str, revision: int, identity: Optional[str]
    ) -> None:
        try:
            self._on_transport_success(model, revision, identity)
        except TypeError:
            # Preserve direct unit-test and third-party constructor compatibility.
            try:
                self._on_transport_success(model, revision)
            except TypeError:
                self._on_transport_success(model)

    def _body(self, model: str, input_items: list[dict[str, Any]], instructions: Optional[str],
              tools: Optional[list[dict[str, Any]]], settings: dict[str, Any], stream: bool) -> dict[str, Any]:
        body: dict[str, Any] = {"model": model, "input": input_items, **_codex_settings(settings)}
        if self._transport == "subscription":
            body["store"] = False
        if stream:
            body["stream"] = True
        if instructions:
            body["instructions"] = instructions
        tool_schemas = self._tool_schemas(tools)
        if tool_schemas:
            body["tools"] = tool_schemas
        converted = self._convert_tool_choice(settings.get("tool_choice"))
        if converted:
            body["tool_choice"] = converted
        return body

    # -- message conversion --------------------------------------------------

    @staticmethod
    def _messages_to_input(
        messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Convert canonical OpenAI-shaped messages to Responses input items.

        System/developer messages are NOT included here — the caller places
        them in the top-level ``instructions`` field instead.  All other
        messages become ``message`` items or ``function_call`` /
        ``function_call_output`` items as appropriate.
        """
        items: list[dict[str, Any]] = []
        for msg in messages:
            if not isinstance(msg, dict):
                logger.warning("Skipping non-dict message in _messages_to_input: %s", type(msg).__name__)
                continue
            role = msg.get("role", "user")
            if role in ("system", "developer"):
                continue  # handled by _extract_instructions
            if role == "user":
                items.append(
                    {
                        "type": "message",
                        "role": "user",
                        "content": _user_content(msg.get("content", "")),
                    }
                )
            elif role == "assistant":
                items.extend(_assistant_items(msg))
            elif role == "tool":
                items.append(_tool_result_item(msg))
        return items

    @staticmethod
    def _convert_tool_choice(tool_choice: Any) -> Any:
        """Convert an OpenAI-compatible ``tool_choice`` to Responses API format.

        Supported inputs:
        - ``None`` or ``"auto"`` → ``None`` (let the model decide)
        - ``"none"`` → ``{"type": "none"}``
        - ``"required"`` → ``{"type": "required"}``
        - ``{"type": "function", "function": {"name": "..."}}`` → ``{"type": "function", "name": "..."}``
        - ``{"type": "function", "name": "..."}`` → ``{"type": "function", "name": "..."}``
        """
        if tool_choice is None or tool_choice == "auto":
            return None
        if tool_choice == "none":
            return {"type": "none"}
        if tool_choice == "required":
            return {"type": "required"}
        if isinstance(tool_choice, str):
            raise ValueError(f"Unsupported tool_choice string: {tool_choice!r}")
        if isinstance(tool_choice, dict):
            tc_type = tool_choice.get("type")
            if tc_type == "function":
                # Support both {"type": "function", "function": {"name": "..."}}
                # and {"type": "function", "name": "..."}.
                name = ""
                fn = tool_choice.get("function", {})
                if isinstance(fn, dict):
                    name = fn.get("name", "")
                if not name:
                    name = tool_choice.get("name", "")
                if name:
                    return {"type": "function", "name": name}
            raise ValueError(
                f"Unsupported tool_choice dict: {tool_choice!r}"
            )
        raise ValueError(f"Unsupported tool_choice type: {type(tool_choice).__name__}")

    @staticmethod
    def _tool_schemas(tools: Optional[list[dict[str, Any]]]) -> Optional[list[dict[str, Any]]]:
        """Convert OpenAI tool schemas to Responses ``tools`` format."""
        if not tools:
            return None
        out = []
        for t in tools:
            if not isinstance(t, dict):
                logger.warning("Skipping non-dict tool entry: %s", type(t).__name__)
                continue
            fn = t.get("function") or t
            if not isinstance(fn, dict):
                fn = {}
            out.append(
                {
                    "type": "function",
                    "name": fn.get("name", ""),
                    "description": fn.get("description", ""),
                    "parameters": fn.get("parameters") or {},
                    "strict": fn.get("strict", False),
                }
            )
        return out if out else None

    # -- ProviderClient interface ---------------------------------------------

    def capabilities(self, model: str) -> ModelCapabilities:
        return capabilities_for(model)

    def complete(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: Optional[list[dict[str, Any]]] = None,
        **settings: Any,
    ) -> AssistantTurn:
        instructions = _extract_instructions(messages)
        input_items = self._messages_to_input(messages)
        body = self._body(model, input_items, instructions, tools, settings, False)

        token, revision, identity = self._resolve_credentials()

        def _do_request() -> httpx.Response:
            return httpx.post(
                self._endpoint(),
                headers=self._headers(token),
                json=body,
                timeout=_DEFAULT_HTTP_TIMEOUT,
                follow_redirects=False,
            )

        resp = _do_request()
        if resp.status_code == 401:
            # Force-clear the token expiry so the next resolve triggers a
            # refresh, then retry exactly once.
            self._codex_clear_token()
            token, revision, identity = self._resolve_credentials()
            resp = _do_request()
            if resp.status_code == 401:
                error = CodexUpstreamError("invalid_token", "Codex OAuth token expired or invalid — sign in again.")
                _notify_transport_error(self._on_transport_error, error)
                raise error
        if resp.status_code != 200:
            logger.debug("Codex Responses API error body: %s", _redact_sensitive(resp.text))
            error = CodexUpstreamError(
                _error_category(resp.status_code, resp.text),
                f"Codex Responses API error (HTTP {resp.status_code})",
            )
            _notify_transport_error(self._on_transport_error, error)
            raise error

        try:
            data = resp.json()
        except (ValueError, TypeError):
            error = CodexUpstreamError("upstream", "Codex Responses API returned invalid JSON")
            _notify_transport_error(self._on_transport_error, error)
            raise error
        if not isinstance(data, dict):
            error = CodexUpstreamError("upstream", "Codex Responses API returned an invalid response")
            _notify_transport_error(self._on_transport_error, error)
            raise error
        try:
            turn = _parse_response(data)
        except CodexUpstreamError as error:
            _notify_transport_error(self._on_transport_error, error)
            raise
        self._transport_succeeded(model, revision, identity)
        return turn

    def stream(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: Optional[list[dict[str, Any]]] = None,
        **settings: Any,
    ):
        instructions = _extract_instructions(messages)
        input_items = self._messages_to_input(messages)
        body = self._body(model, input_items, instructions, tools, settings, True)

        with httpx.Client(timeout=_DEFAULT_HTTP_TIMEOUT, follow_redirects=False) as client:
            # Keep each response inside its context manager.  In particular, do
            # not use ``client.post`` here: that buffers the complete SSE body
            # before the first chunk can reach the engine, and can leave an
            # abandoned response alive when a consumer cancels the generator.
            token, revision, identity = self._resolve_credentials()
            for attempt in range(2):
                with client.stream(
                    "POST",
                    self._endpoint(),
                    headers=self._headers(token),
                    json=body,
                ) as response:
                    if response.status_code == 401:
                        if attempt == 0:
                            # The response context is closed before the retry.
                            # Force-clear the token expiry so the next resolve
                            # triggers a refresh, then retry exactly once.
                            self._codex_clear_token()
                            token, revision, identity = self._resolve_credentials()
                            continue
                        error = CodexUpstreamError("invalid_token", "Codex OAuth token expired or invalid — sign in again.")
                        _notify_transport_error(self._on_transport_error, error)
                        raise error
                    if response.status_code != 200:
                        logger.debug("Codex Responses API error body: %s", _redact_sensitive(response.text))
                        error = CodexUpstreamError(_error_category(response.status_code, response.text), "Codex upstream request failed")
                        _notify_transport_error(self._on_transport_error, error)
                        raise error

                    # iter_lines() is consumed while the response context is
                    # open, so timeout, disconnect, and generator cancellation
                    # all unwind through httpx's response/client cleanup.
                    try:
                        yield from _parse_stream(response.iter_lines())
                    except CodexUpstreamError as error:
                        _notify_transport_error(self._on_transport_error, error)
                        raise
                    self._transport_succeeded(model, revision, identity)
                    return


# -- pure conversion helpers ---------------------------------------------------


def _extract_instructions(
    messages: list[dict[str, Any]],
) -> Optional[str]:
    """Extract all system/developer messages and concatenate them in order
    separated by newlines for the top-level ``instructions`` field.

    Empty messages are skipped. If none are found, returns None.
    """
    parts: list[str] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role", "")
        if role not in ("system", "developer"):
            continue
        content = msg.get("content", "")
        if isinstance(content, str):
            if content:
                parts.append(content)
        elif isinstance(content, list):
            texts = [
                (p.get("text") or "") if isinstance(p.get("text"), str) else ""
                for p in content
                if isinstance(p, dict) and p.get("type") == "text"
            ]
            joined = "".join(texts)
            if joined:
                parts.append(joined)
    return "\n".join(parts) if parts else None


def _user_content(content: Any) -> list[dict[str, Any]]:
    """Convert canonical content (str or content-parts list) to Responses content array."""
    if isinstance(content, str):
        return [{"type": "input_text", "text": content}] if content else []
    parts: list[dict[str, Any]] = []
    for part in content or []:
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind == "text":
            text = part.get("text", "")
            if text:
                parts.append({"type": "input_text", "text": text})
        elif kind == "image_url":
            image_url_val = part.get("image_url")
            url = image_url_val.get("url", "") if isinstance(image_url_val, dict) else ""
            if url:
                parts.append({"type": "input_image", "image_url": url})
        elif kind == "file":
            file_val = part.get("file")
            file_data = file_val.get("file_data", "") if isinstance(file_val, dict) else ""
            if file_data:
                parts.append({"type": "input_file", "file_data": file_data})
    return parts


def _assistant_items(msg: dict[str, Any]) -> list[dict[str, Any]]:
    """Convert an assistant message to a list of Responses input items.

    The text content (if any) becomes a ``message`` item.  Each tool call in
    ``msg["tool_calls"]`` becomes a separate ``function_call`` output item
    (``status: "completed"``) since the Responses API uses independent
    function_call items rather than nested ``tool_calls`` on a message.
    """
    items: list[dict[str, Any]] = []

    text = msg.get("content", "")
    if text:
        content_parts = [{"type": "output_text", "text": text}]
        items.append({"type": "message", "role": "assistant", "content": content_parts})

    for tc in msg.get("tool_calls") or []:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function", {})
        if not isinstance(fn, dict):
            fn = {}
        call_id = tc.get("id", "")
        items.append(
            {
                "type": "function_call",
                "id": call_id,
                "call_id": call_id,
                "name": fn.get("name", ""),
                "arguments": fn.get("arguments", "{}"),
                "status": "completed",
            }
        )
    return items if items else [{"type": "message", "role": "assistant", "content": []}]


def _tool_result_item(msg: dict[str, Any]) -> dict[str, Any]:
    """Build a Responses ``function_call_output`` item from a canonical tool message."""
    output = msg.get("content", "")
    if not isinstance(output, str):
        output = json.dumps(output) if output is not None else ""
    return {
        "type": "function_call_output",
        "call_id": msg.get("tool_call_id", ""),
        "output": output,
    }


def _parse_response(data: dict[str, Any]) -> AssistantTurn:
    """Parse a non-streaming Responses API response into an AssistantTurn."""
    if not isinstance(data, dict):
        raise RuntimeError(f"_parse_response expected dict, got {type(data).__name__}")
    text_parts: list[str] = []
    tool_calls: list[ToolCall] = []
    finish_reason: Optional[str] = None
    reasoning: list[str] = []

    for output in (data.get("output") or []):
        if not isinstance(output, dict):
            continue
        otype = output.get("type", "")
        if otype == "message":
            content = output.get("content")
            if not isinstance(content, list):
                content = []
            for part in content:
                if not isinstance(part, dict):
                    continue
                ptype = part.get("type", "")
                if ptype == "output_text":
                    text = part.get("text", "")
                    if not isinstance(text, str):
                        text = ""
                    text_parts.append(text)
                elif ptype == "reasoning":
                    summary = part.get("summary")
                    if not isinstance(summary, list):
                        summary = []
                    for s in summary:
                        if isinstance(s, dict):
                            t = s.get("text", "")
                            if isinstance(t, str):
                                reasoning.append(t)
        elif otype == "reasoning":
            # Standalone reasoning output item (type: "reasoning").
            # May carry summary (list of text objects) or direct text.
            summary = output.get("summary", "")
            if isinstance(summary, list):
                for s in summary:
                    if isinstance(s, dict):
                        t = s.get("text", "")
                        if isinstance(t, str):
                            reasoning.append(t)
            elif isinstance(summary, str) and summary:
                reasoning.append(summary)
            text_val = output.get("text", "")
            if isinstance(text_val, str) and text_val:
                reasoning.append(text_val)

        elif otype == "function_call":
            # Responses API function-call items carry both ``id`` (item identity)
            # and ``call_id`` (stable identifier for ``function_call_output``
            # correlation). Prefer ``call_id`` as the canonical ID.
            call_id = output.get("call_id") or output.get("id", "")
            name = output.get("name") or ""
            raw_args = output.get("arguments", "{}")
            if not isinstance(raw_args, str):
                raw_args = "{}"
            parsed_error: Optional[str] = None
            try:
                arguments = json.loads(raw_args) if raw_args else {}
            except (json.JSONDecodeError, TypeError) as exc:
                arguments = {}
                parsed_error = str(exc)
            tool_calls.append(
                ToolCall(id=call_id, name=name, arguments=arguments, parsed_error=parsed_error, raw_arguments=raw_args)
            )

    status = data.get("status", "completed")
    if status != "completed":
        if status == "failed":
            raise CodexUpstreamError(
                _error_category(502, json.dumps(data.get("error", {}))),
                "Codex response failed",
            )
        incomplete = data.get("incomplete_details")
        if not isinstance(incomplete, dict):
            incomplete = {}
        raise CodexUpstreamError(
            _error_category(502, json.dumps(data)), "Codex response incomplete"
        )

    extras: dict[str, Any] = {}
    if "id" in data:
        extras["id"] = data["id"]
    if "model" in data:
        extras["model"] = data["model"]
    if "usage" in data:
        extras["usage"] = data["usage"]

    return AssistantTurn(
        text="".join(text_parts) or None,
        tool_calls=tool_calls,
        finish_reason=finish_reason,
        reasoning="".join(reasoning) or None,
        raw=data,
        extras=extras,
    )


# Responses API SSE event types have evolved over time.  Early versions sent
# unprefixed event types such as ``output_item.added``, while later versions
# prefix them with ``response.`` (e.g. ``response.output_item.added``).  To
# remain compatible with both, we strip the ``response.`` prefix on every event
# before matching.  The same applies to reasoning summary event names, which
# have been seen as both ``response.reasoning_summary.delta`` and
# ``response.reasoning_summary_text.delta``.
_RESPONSES_API_EVENT_PREFIX = "response."


def _strip_event_prefix(etype: str) -> str:
    """Remove the ``response.`` prefix from an SSE event type if present."""
    return etype[len(_RESPONSES_API_EVENT_PREFIX):] if etype.startswith(_RESPONSES_API_EVENT_PREFIX) else etype


def _parse_stream(lines) -> Any:
    """Parse streaming SSE lines from the Responses API, yielding StreamChunks.

    Function calls are tracked by output index (integer) rather than string call ID
    to guarantee correct ordering.  The ``call_id`` from the Responses API is the
    canonical identifier for ``function_call_output`` correlation; it is preferred
    over the item-level ``id``.

    Event types are normalized by stripping any ``response.`` prefix so that both
    ``output_item.added`` and ``response.output_item.added`` are handled identically
    (see ``_RESPONSES_API_EVENT_PREFIX``).
    """
    text_parts: list[str] = []
    saw_completed = False
    reasoning_parts: list[str] = []
    # Track function calls by output index for correct ordering.
    tool_accum: dict[int, dict[str, str]] = {}
    # Map both item_id and call_id to the output index so any event can find its accumulator.
    call_id_to_index: dict[str, int] = {}
    # Maps the Responses API item ``id`` to its ``call_id`` so delta events (which
    # carry ``item_id``) can resolve the canonical identifier for ToolCall.
    item_id_to_call_id: dict[str, str] = {}
    next_output_index = 0
    finish_reason: Optional[str] = None
    extras: dict[str, Any] = {}

    for line in lines:
        if not line.startswith("data:"):
            continue
        payload = line[5:].lstrip()
        if payload == "[DONE]":
            break
        try:
            event = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        etype = event.get("type", "")
        if not isinstance(etype, str):
            continue
        etype = _strip_event_prefix(etype)
        if etype == "output_text.delta":
            delta = event.get("delta", "")
            if isinstance(delta, str) and delta:
                text_parts.append(delta)
                yield StreamChunk(text_delta=delta)

        elif etype == "reasoning.delta":
            delta = event.get("delta", "")
            if isinstance(delta, str) and delta:
                reasoning_parts.append(delta)
                yield StreamChunk(reasoning_delta=delta)

        elif etype in ("reasoning_summary.delta", "reasoning_summary_text.delta"):
            delta = event.get("delta", "")
            if isinstance(delta, str) and delta:
                reasoning_parts.append(delta)
                yield StreamChunk(reasoning_delta=delta)

        elif etype == "function_call_arguments.delta":
            item_id = event.get("item_id", "")
            delta = event.get("delta", "")
            if not isinstance(delta, str):
                delta = ""
            output_index = event.get("output_index")
            # Determine the canonical call_id from the item_id mapping, or use item_id as fallback.
            canonical_id = item_id_to_call_id.get(item_id, item_id or "")
            # Determine index: prefer output_index from event, then lookup by canonical_id or item_id.
            if output_index is not None:
                try:
                    idx = int(output_index)
                except (TypeError, ValueError):
                    idx = next_output_index
                    next_output_index += 1
            elif canonical_id in call_id_to_index:
                idx = call_id_to_index[canonical_id]
            elif item_id in call_id_to_index:
                idx = call_id_to_index[item_id]
            else:
                idx = next_output_index
                next_output_index += 1
            # Always persist the mapping so subsequent events find the same index.
            if canonical_id:
                call_id_to_index[canonical_id] = idx
            if item_id and item_id != canonical_id:
                call_id_to_index[item_id] = idx
            if not canonical_id and item_id:
                canonical_id = item_id
            acc = tool_accum.setdefault(idx, {"id": canonical_id, "name": "", "args": ""})
            if canonical_id:
                acc["id"] = canonical_id
            if delta:
                acc["args"] += delta

        elif etype == "function_call_arguments.done":
            item_id = event.get("item_id", "")
            name = event.get("name", "")
            output_index = event.get("output_index")
            canonical_id = item_id_to_call_id.get(item_id, item_id or "")
            if output_index is not None:
                try:
                    idx = int(output_index)
                except (TypeError, ValueError):
                    idx = next_output_index
                    next_output_index += 1
            elif canonical_id in call_id_to_index:
                idx = call_id_to_index[canonical_id]
            elif item_id in call_id_to_index:
                idx = call_id_to_index[item_id]
            else:
                idx = next_output_index
                next_output_index += 1
            # Persist mapping for any identifier we resolved.
            if canonical_id:
                call_id_to_index[canonical_id] = idx
            if item_id and item_id != canonical_id:
                call_id_to_index[item_id] = idx
            # Always create/update the accumulator entry so the tool call is
            # never silently dropped, even when arguments are empty or missing.
            if idx not in tool_accum:
                tool_accum[idx] = {"id": canonical_id or "", "name": name, "args": ""}
            tool_accum[idx]["name"] = name
            tool_accum[idx]["id"] = canonical_id or tool_accum[idx]["id"]
            # The .done event carries the complete arguments JSON string.
            # Set it here (overwrite) rather than relying solely on delta accumulation,
            # because the API may skip delta events for small arguments.
            arguments = event.get("arguments", "")
            if isinstance(arguments, str) and arguments:
                tool_accum[idx]["args"] = arguments
            elif not isinstance(arguments, str) or not arguments:
                # Malformed .done event with empty/missing arguments — set a
                # diagnostic parse error so the tool call is not silently lost.
                if not tool_accum[idx]["args"]:
                    tool_accum[idx]["args"] = "{}"
                tool_accum[idx]["_parse_error"] = (
                    "function_call_arguments.done event with empty or missing arguments"
                )

        elif etype == "output_item.added":
            # Track new output items by their index.
            item = event.get("item", {})
            if isinstance(item, dict) and item.get("type") == "function_call":
                item_id = item.get("id", "")
                # Prefer call_id as the canonical ToolCall identifier.
                call_id = item.get("call_id") or item_id
                output_index = event.get("output_index")
                if output_index is not None:
                    try:
                        idx = int(output_index)
                    except (TypeError, ValueError):
                        continue
                    if idx >= next_output_index:
                        next_output_index = idx + 1
                    # Index by both identifiers so any event can find the accumulator.
                    call_id_to_index[call_id] = idx
                    if item_id and item_id != call_id:
                        call_id_to_index[item_id] = idx
                        item_id_to_call_id[item_id] = call_id
                    acc = tool_accum.setdefault(idx, {"id": call_id, "name": "", "args": ""})
                    acc["name"] = item.get("name", acc["name"])

            elif isinstance(item, dict) and item.get("type") == "reasoning":
                # Standalone reasoning item added — extract initial text / summary.
                summary = item.get("summary", "")
                if isinstance(summary, list):
                    for s in summary:
                        if isinstance(s, dict):
                            text = s.get("text", "")
                            if isinstance(text, str) and text:
                                reasoning_parts.append(text)
                                yield StreamChunk(reasoning_delta=text)
                elif isinstance(summary, str) and summary:
                    reasoning_parts.append(summary)
                    yield StreamChunk(reasoning_delta=summary)

        elif etype == "output_item.done":
            # Final metadata for an output item (name may arrive here).
            item = event.get("item", {})
            if isinstance(item, dict) and item.get("type") == "function_call":
                item_id = item.get("id", "")
                call_id = item.get("call_id") or item_id
                output_index = event.get("output_index")
                if output_index is not None:
                    try:
                        idx = int(output_index)
                    except (TypeError, ValueError):
                        idx = next_output_index
                        next_output_index += 1
                elif call_id in call_id_to_index:
                    idx = call_id_to_index[call_id]
                elif item_id in call_id_to_index:
                    idx = call_id_to_index[item_id]
                else:
                    idx = next_output_index
                    next_output_index += 1
                # Always persist mappings so subsequent delta events can find
                # the correct accumulator — even when output_index was absent.
                call_id_to_index[call_id] = idx
                if item_id and item_id != call_id:
                    call_id_to_index[item_id] = idx
                    item_id_to_call_id[item_id] = call_id
                if idx not in tool_accum:
                    tool_accum[idx] = {"id": call_id, "name": "", "args": ""}
                tool_accum[idx]["name"] = item.get("name", tool_accum[idx]["name"])
                tool_accum[idx]["id"] = call_id or tool_accum[idx]["id"]
                # If arguments haven't arrived via delta, grab them from the item.
                if not tool_accum[idx]["args"]:
                    raw_args = item.get("arguments", "")
                    if raw_args:
                        tool_accum[idx]["args"] = raw_args

            elif isinstance(item, dict) and item.get("type") == "reasoning":
                # Reasoning item completed; text already accumulated via deltas.
                pass

        elif etype == "completed":
            # Metadata (id/model/usage/status) lives in a nested "response" key.
            raw_resp = event.get("response")
            resp = raw_resp if isinstance(raw_resp, dict) else event
            if not isinstance(resp, dict) or resp.get("status") != "completed":
                status = resp.get("status") if isinstance(resp, dict) else "malformed"
                if status == "failed":
                    error = resp.get("error", {})
                    if not isinstance(error, dict):
                        error = {}
                    raise CodexUpstreamError(_error_category(502, json.dumps(error)), "Codex stream failed")
                if status == "incomplete":
                    raise CodexUpstreamError(_error_category(502, json.dumps(resp)), "Codex stream incomplete")
                raise CodexUpstreamError("upstream", "Codex stream did not complete")
            saw_completed = True
            if "id" in resp:
                extras["id"] = resp["id"]
            if "model" in resp:
                extras["model"] = resp["model"]
            if "usage" in resp:
                extras["usage"] = resp["usage"]

        elif etype == "error":
            raise CodexUpstreamError(
                _error_category(502, str(event.get("code", "")) + " " + str(event.get("message", ""))),
                "Codex stream reported an upstream error",
            )

    if not saw_completed:
        raise CodexUpstreamError("upstream", "Codex stream ended before completion")

    # Build tool calls in output index order (integer sort).
    tool_calls = []
    for idx in sorted(tool_accum):
        acc = tool_accum[idx]
        parsed_error: Optional[str] = None
        raw_str = acc["args"]
        try:
            arguments = json.loads(raw_str) if raw_str else {}
        except (json.JSONDecodeError, TypeError) as exc:
            arguments = {}
            parsed_error = str(exc)
        # Prefer a _parse_error marker set by the .done handler (malformed event)
        # over a JSON decode error on the (empty) arguments string.
        if not parsed_error and acc.get("_parse_error"):
            parsed_error = acc["_parse_error"]
            raw_str = "{}"
        tool_calls.append(
            ToolCall(id=acc["id"], name=acc["name"], arguments=arguments, parsed_error=parsed_error, raw_arguments=raw_str)
        )

    yield StreamChunk(
        turn=AssistantTurn(
            text="".join(text_parts) or None,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            reasoning="".join(reasoning_parts) or None,
            extras=extras,
        )
    )
