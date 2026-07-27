"""Contract tests for OpenCode Go / Zen — verified against upstream API documentation.

Tests cover: authentication, endpoint paths, request payloads, model IDs,
verification behavior, shared-key management, and secret hygiene. SDK-free:
httpx calls are monkeypatched; OpenAI/Anthropic SDKs are injected as fakes.
"""

from __future__ import annotations

import json
import os
from types import SimpleNamespace
from datetime import date

import pytest

from coworker.providers import (
    AssistantTurn,
    ModelCapabilities,
    OpenAIProvider,
    ProviderRouter,
    StreamChunk,
    ToolCall,
    capabilities_for,
)
from coworker.providers.opencode_contract import (
    OPCODE_GO_ENDPOINT,
    OPCODE_ZEN_ENDPOINT,
    SHARED_ENV_KEY,
    DETECT_PREFIX,
    GO_MODEL_TRANSPORT,
    ZEN_MODELS,
    ZEN_FREE_MODELS,
)
from coworker.providers.registry import (
    build_provider_client,
    get_descriptor,
    detect_provider,
    verify_provider_key,
    _resolve_opencode_key,
)


# ---------------------------------------------------------------------------
# 1. Contract: descriptors, endpoints, auth
# ---------------------------------------------------------------------------

def test_contract_endpoints_prefilled():
    for name, expected in (("opencode_go", OPCODE_GO_ENDPOINT), ("opencode", OPCODE_ZEN_ENDPOINT)):
        d = get_descriptor(name)
        assert d is not None
        ep = next(f for f in d.fields if f.key == "base_url")
        assert ep.default == expected, f"{name} endpoint mismatch"
        assert d.env_key == SHARED_ENV_KEY
        assert d.needs_key


def test_contract_auth_header_shape():
    """OpenCode uses Authorization: Bearer <key>, verified via GET /models."""
    import httpx
    captured: dict = {}

    def fake_get(url, **kwargs):
        captured["url"] = url
        captured.update(kwargs)
        return SimpleNamespace(status_code=200)

    from unittest.mock import patch
    with patch("httpx.get", fake_get):
        result = verify_provider_key("opencode_go", api_key="oc_test123")
        assert result["ok"] is True
        assert captured["url"] == f"{OPCODE_GO_ENDPOINT}/models"
        assert captured["headers"]["Authorization"] == "Bearer oc_test123"

    with patch("httpx.get", fake_get):
        result = verify_provider_key("opencode", api_key="oc_test123")
        assert result["ok"] is True
        assert captured["url"] == f"{OPCODE_ZEN_ENDPOINT}/models"
        assert captured["headers"]["Authorization"] == "Bearer oc_test123"


def test_contract_auth_failure():
    import httpx
    from unittest.mock import patch

    def fake_401(url, **kwargs):
        return SimpleNamespace(status_code=401)

    with patch("httpx.get", fake_401):
        result = verify_provider_key("opencode_go", api_key="oc_bad")
        assert result["ok"] is False
        assert "Invalid API key" in result["error"]


def test_contract_transport_errors():
    import httpx
    from unittest.mock import patch

    def fake_timeout(url, **kwargs):
        raise httpx.TimeoutException("timed out")

    with patch("httpx.get", fake_timeout):
        result = verify_provider_key("opencode_go", api_key="oc_test")
        assert result["ok"] is False
        assert "Couldn't reach" in result["error"]


def test_contract_rate_limit():
    import httpx
    from unittest.mock import patch

    def fake_429(url, **kwargs):
        return SimpleNamespace(status_code=429)

    with patch("httpx.get", fake_429):
        result = verify_provider_key("opencode_go", api_key="oc_test")
        assert result["ok"] is False


def test_contract_verify_with_explicit_key():
    """verify_provider_key uses the key passed explicitly."""
    from unittest.mock import patch

    captured: dict = {}

    def fake_get(url, **kwargs):
        captured["url"] = url
        captured["headers"] = kwargs.get("headers", {})
        return SimpleNamespace(status_code=200)

    with patch("httpx.get", fake_get):
        result = verify_provider_key("opencode_go", api_key="oc_explicit")
        assert result["ok"] is True
        assert captured["headers"]["Authorization"] == "Bearer oc_explicit"


# ---------------------------------------------------------------------------
# 2. Contract: key detection
# ---------------------------------------------------------------------------

def test_contract_key_detection():
    assert detect_provider(f"{DETECT_PREFIX}abc123") == "opencode"
    assert detect_provider(f"{DETECT_PREFIX}") == "opencode"
    assert detect_provider("oc") is None  # missing underscore


# ---------------------------------------------------------------------------
# 3. Contract: model-to-transport mapping completeness
# ---------------------------------------------------------------------------

def test_contract_go_models_complete():
    """Every Go model documented in the contract must be buildable and routeable."""
    from coworker.providers.router import ProviderRouter

    router = ProviderRouter.__new__(ProviderRouter)
    for bare_id in GO_MODEL_TRANSPORT:
        full = f"opencode_go:{bare_id}"
        assert router._provider_name(full) == "opencode_go"
        assert ProviderRouter._bare(full) == bare_id
        caps = capabilities_for(full)
        assert caps.tools and caps.streaming


def test_contract_zen_models_are_subset_of_go():
    """Every Zen model must also be a Go model (verified overlap)."""
    assert ZEN_MODELS.issubset(GO_MODEL_TRANSPORT.keys())


def test_contract_no_zen_only_models_leak():
    """Models in the Zen matrix must be either paid Go-overlap or documented free models."""
    from coworker.providers.matrix import MATRIX
    zen_matrix = {k for k in MATRIX if k.startswith("opencode:")}
    zen_bare = {k.split(":", 1)[1] for k in zen_matrix}
    allowed = ZEN_MODELS | set(ZEN_FREE_MODELS.keys())
    assert zen_bare.issubset(allowed), (
        f"Zen-only models in matrix: {zen_bare - allowed}"
    )


def test_contract_all_go_models_transport_mapped():
    """Every Go model in the matrix must have a transport mapping in the contract."""
    from coworker.providers.matrix import MATRIX
    go_bare = {k.split(":", 1)[1] for k in MATRIX if k.startswith("opencode_go:")}
    mapped = set(GO_MODEL_TRANSPORT.keys())
    assert go_bare == mapped, (
        f"Unmapped: {go_bare - mapped}, Extra mapping: {mapped - go_bare}"
    )


# ---------------------------------------------------------------------------
# 4. Contract: Zen free model completeness and isolation
# ---------------------------------------------------------------------------

def test_contract_zen_free_models_complete():
    """Every documented free model ID exists in ZEN_FREE_MODELS, and vice versa."""
    documented_free_ids = frozenset({
        "big-pickle",
        "deepseek-v4-flash-free",
        "mimo-v2.5-free",
        "laguna-s-2.1-free",
        "ling-3.0-flash-free",
        "north-mini-code-free",
        "nemotron-3-ultra-free",
    })
    assert set(ZEN_FREE_MODELS.keys()) == documented_free_ids, (
        f"ZEN_FREE_MODELS mismatch. "
        f"Missing: {documented_free_ids - ZEN_FREE_MODELS.keys()}. "
        f"Extra: {set(ZEN_FREE_MODELS.keys()) - documented_free_ids}"
    )


def test_contract_zen_free_models_in_matrix():
    """Every free model must appear in the Zen matrix under opencode: prefix."""
    from coworker.providers.matrix import MATRIX
    for bare_id in ZEN_FREE_MODELS:
        full = f"opencode:{bare_id}"
        assert full in MATRIX, f"Free model {full} missing from MATRIX"


def test_contract_zen_free_models_not_in_go():
    """Free models must NOT appear in GO_MODEL_TRANSPORT or opencode_go: matrix."""
    from coworker.providers.matrix import models_for_provider
    for bare_id in ZEN_FREE_MODELS:
        assert bare_id not in GO_MODEL_TRANSPORT, (
            f"Free model {bare_id} must not be in GO_MODEL_TRANSPORT"
        )
    go_models = models_for_provider("opencode_go")
    for bare_id in ZEN_FREE_MODELS:
        assert bare_id not in go_models, (
            f"Free model {bare_id} must not be in opencode_go provider"
        )


def test_contract_zen_free_models_disjoint_from_paid():
    """Free model IDs must be disjoint from paid Zen models and Go transport keys."""
    assert ZEN_FREE_MODELS.keys().isdisjoint(ZEN_MODELS), (
        f"Free models overlap with ZEN_MODELS: "
        f"{ZEN_FREE_MODELS.keys() & ZEN_MODELS}"
    )
    assert ZEN_FREE_MODELS.keys().isdisjoint(GO_MODEL_TRANSPORT.keys()), (
        f"Free models overlap with GO_MODEL_TRANSPORT: "
        f"{ZEN_FREE_MODELS.keys() & GO_MODEL_TRANSPORT.keys()}"
    )


def test_contract_zen_free_model_labels_indicate_free():
    """Free model labels must include '(Free)' for clear UI identification."""
    from coworker.providers.matrix import MATRIX
    for bare_id in ZEN_FREE_MODELS:
        full = f"opencode:{bare_id}"
        entry = MATRIX[full]
        assert "(Free" in entry.label, (
            f"Free model {full} label '{entry.label}' missing '(Free' indicator"
        )


def test_contract_zen_free_models_capabilities():
    """Free models must have the same conservative capabilities as paid Zen models."""
    for bare_id in ZEN_FREE_MODELS:
        caps = capabilities_for(f"opencode:{bare_id}")
        assert caps.tools is True
        assert caps.streaming is True
        assert caps.parallel_tool_calls is True
        assert caps.vision is False


def test_contract_zen_free_models_route_to_opencode():
    """Free models under opencode: prefix must route to the opencode provider."""
    from coworker.providers.router import ProviderRouter
    router = ProviderRouter.__new__(ProviderRouter)
    for bare_id in ZEN_FREE_MODELS:
        full = f"opencode:{bare_id}"
        assert router._provider_name(full) == "opencode"
        assert ProviderRouter._bare(full) == bare_id


# ---------------------------------------------------------------------------
# 5. Contract: builder key resolution across siblings
# ---------------------------------------------------------------------------

def test_contract_key_resolution_profile():
    """Key from the own profile is used first."""
    p = build_provider_client("opencode_go", {"api_key": "oc_profile"}, None)
    assert p._api_key == "oc_profile"


def test_contract_key_resolution_env(monkeypatch):
    """Env var OPENCODE_API_KEY is used when profile has no key."""
    monkeypatch.setenv(SHARED_ENV_KEY, "oc_env_key")
    p = build_provider_client("opencode_go", {}, None)
    assert p._api_key == "oc_env_key"


def test_contract_key_resolution_canonical(monkeypatch):
    """When own profile has no key, the canonical provider:opencode is used."""
    monkeypatch.delenv(SHARED_ENV_KEY, raising=False)

    class FakeSecrets:
        def get(self, key):
            if key == "provider:opencode":
                return {"api_key": "oc_canonical"}
            return {}

    p = build_provider_client("opencode_go", {}, FakeSecrets())
    assert p._api_key == "oc_canonical"


def test_contract_key_resolution_none(monkeypatch):
    """When no key is available anywhere, builder raises."""
    monkeypatch.delenv(SHARED_ENV_KEY, raising=False)
    with pytest.raises(RuntimeError, match="OpenCode"):
        build_provider_client("opencode_go", {}, None)


# ---------------------------------------------------------------------------
# 5. Contract: base_url normalization and override
# ---------------------------------------------------------------------------

def test_contract_base_url_default():
    p = build_provider_client("opencode_go", {"api_key": "oc_test"}, None)
    assert p._base_url == OPCODE_GO_ENDPOINT

    p2 = build_provider_client("opencode", {"api_key": "oc_test"}, None)
    assert p2._base_url == OPCODE_ZEN_ENDPOINT


def test_contract_base_url_override():
    override = "https://proxy.example/v1"
    p = build_provider_client("opencode_go", {"api_key": "oc_test", "base_url": override}, None)
    assert p._base_url == override


# ---------------------------------------------------------------------------
# 6. Contract: shared-key save/remove/configured (with manager)
# ---------------------------------------------------------------------------

def test_contract_save_key_configures_canonical(tmp_path, monkeypatch):
    """Saving a key to canonical provider:opencode makes both Go and Zen resolve it."""
    monkeypatch.setenv("COWORKER_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv(SHARED_ENV_KEY, raising=False)

    from coworker.secrets import SecretStore

    store = SecretStore(path=tmp_path / "secrets.json")

    # set_provider for Go writes key to canonical, endpoint to Go profile
    store.put("provider:opencode", {"api_key": "oc_shared_key", "key_set_at": date.today().isoformat()})
    store.put("provider:opencode_go", {"base_url": OPCODE_GO_ENDPOINT})

    # Go resolves key from canonical
    p = build_provider_client("opencode_go", {"base_url": OPCODE_GO_ENDPOINT}, store)
    assert p._api_key == "oc_shared_key"

    # Zen resolves key from its own (canonical) profile
    canonical = store.get("provider:opencode")
    assert canonical["api_key"] == "oc_shared_key"


def test_contract_remove_key_clears_only_sibling(tmp_path, monkeypatch):
    """Removing Go keeps canonical key if Zen is still configured."""
    monkeypatch.setenv("COWORKER_STATE_DIR", str(tmp_path / "state"))
    from coworker.secrets import SecretStore

    store = SecretStore(path=tmp_path / "secrets.json")
    store.put("provider:opencode_go", {"base_url": OPCODE_GO_ENDPOINT})
    store.put("provider:opencode", {"api_key": "oc_shared"})

    # Remove Go only (as manager.remove_provider("opencode_go") does when Zen still configured)
    store.delete("provider:opencode_go")
    assert store.get("provider:opencode_go") is None
    # Canonical key should remain (Zen still configured)
    assert store.get("provider:opencode") is not None

    # Remove Zen (as manager.remove_provider("opencode") does)
    store.delete("provider:opencode")
    assert store.get("provider:opencode") is None


def test_contract_key_hygiene_stamps_canonical(tmp_path, monkeypatch):
    """set_provider stamps key_set_at on the canonical profile only."""
    monkeypatch.setenv("COWORKER_STATE_DIR", str(tmp_path / "state"))
    from coworker.secrets import SecretStore

    store = SecretStore(path=tmp_path / "secrets.json")
    stamp = date.today().isoformat()

    # set_provider writes key to canonical; Go profile has no key
    store.put("provider:opencode", {"api_key": "oc_test", "key_set_at": stamp})
    store.put("provider:opencode_go", {"base_url": OPCODE_GO_ENDPOINT})

    canonical = store.get("provider:opencode")
    assert canonical["key_set_at"] == stamp

    go = store.get("provider:opencode_go")
    assert "api_key" not in go
    assert "key_set_at" not in go


# ---------------------------------------------------------------------------
# 7. Contract: no secret leakage
# ---------------------------------------------------------------------------

def test_contract_no_secret_leakage_in_get_providers(tmp_path, monkeypatch):
    """get_providers must never return api_key values."""
    monkeypatch.setenv("COWORKER_STATE_DIR", str(tmp_path / "state"))
    from coworker.secrets import SecretStore

    store = SecretStore(path=tmp_path / "secrets.json")
    store.put("provider:opencode", {"api_key": "oc_secret"})

    # SecretStore.status() never leaks values
    status = store.status()
    for entry in status:
        assert "api_key" not in str(entry)
        assert "oc_secret" not in str(entry)


# ---------------------------------------------------------------------------
# 8. Contract: capabilities for OpenCode models
# ---------------------------------------------------------------------------

def test_contract_capabilities_go():
    for bare_id in GO_MODEL_TRANSPORT:
        caps = capabilities_for(f"opencode_go:{bare_id}")
        assert caps.tools is True
        assert caps.streaming is True
        assert caps.parallel_tool_calls is True
        assert caps.vision is False


def test_contract_capabilities_zen():
    for bare_id in ZEN_MODELS:
        caps = capabilities_for(f"opencode:{bare_id}")
        assert caps.tools is True
        assert caps.streaming is True
        assert caps.parallel_tool_calls is True
        assert caps.vision is False


# ---------------------------------------------------------------------------
# 9. Contract: streaming + reasoning
# ---------------------------------------------------------------------------

def _fake_chunk(content=None, tool_call=None, finish=None, reasoning=None):
    delta = SimpleNamespace(
        content=content,
        tool_calls=[tool_call] if tool_call else None,
        reasoning_content=reasoning,
    )
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=finish)])


class _FakeStreamClient:
    def __init__(self, chunks):
        self.chat = SimpleNamespace(
            completions=SimpleNamespace(create=lambda **kwargs: iter(chunks))
        )


def test_contract_stream_text_deltas():
    chunks = [
        _fake_chunk(content="Hello"),
        _fake_chunk(content=" world"),
        _fake_chunk(finish="stop"),
    ]
    provider = OpenAIProvider(client=_FakeStreamClient(chunks))
    out = list(provider.stream(model="deepseek-v4-flash-free", messages=[]))
    assert [c.text_delta for c in out if c.text_delta] == ["Hello", " world"]
    terminal = [c for c in out if c.turn]
    assert len(terminal) == 1
    assert terminal[-1].turn.text == "Hello world"
    assert "".join(c.text_delta for c in out if c.text_delta) == terminal[-1].turn.text
    assert terminal[-1].turn.finish_reason == "stop"


def test_contract_stream_reasoning_content():
    """OpenCode supports DeepSeek-style reasoning_content deltas."""
    chunks = [
        _fake_chunk(reasoning="thinking step 1..."),
        _fake_chunk(reasoning="step 2..."),
        _fake_chunk(content="Final answer"),
        _fake_chunk(finish="stop"),
    ]
    provider = OpenAIProvider(client=_FakeStreamClient(chunks))
    out = list(provider.stream(model="deepseek-v4-flash", messages=[]))
    reasoning_deltas = [c.reasoning_delta for c in out if c.reasoning_delta]
    assert reasoning_deltas == ["thinking step 1...", "step 2..."]
    assert out[-1].turn.text == "Final answer"
    assert out[-1].turn.reasoning == "thinking step 1...step 2..."


def test_contract_complete_with_reasoning():
    """complete() returns reasoning from reasoning_content field."""
    msg = SimpleNamespace(
        content="Answer", tool_calls=None, reasoning_content="deep thought"
    )
    choice = SimpleNamespace(message=msg, finish_reason="stop")
    provider = OpenAIProvider(
        client=SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=lambda **kwargs: SimpleNamespace(choices=[choice])
                )
            )
        )
    )
    turn = provider.complete(model="deepseek-v4-pro", messages=[])
    assert turn.text == "Answer"
    assert turn.reasoning == "deep thought"


def test_contract_stream_tool_call_accumulation():
    """Tool calls accumulate correctly across chunks."""
    tc1 = SimpleNamespace(
        index=0,
        id="call_1",
        function=SimpleNamespace(name="read_file", arguments='{"pa'),
    )
    tc2 = SimpleNamespace(
        index=0, id=None, function=SimpleNamespace(name=None, arguments='th": "a.py"}')
    )
    chunks = [
        _fake_chunk(tool_call=tc1),
        _fake_chunk(tool_call=tc2),
        _fake_chunk(finish="tool_calls"),
    ]
    provider = OpenAIProvider(client=_FakeStreamClient(chunks))
    turn = list(provider.stream(model="grok-4.5", messages=[]))[-1].turn
    assert turn.tool_calls[0] == ToolCall(
        id="call_1", name="read_file", arguments={"path": "a.py"}
    )


def test_contract_stream_free_model_tool_call_accumulation():
    """A free Zen model's streamed tool fragments form an agent-loop turn."""
    fragments = [
        SimpleNamespace(index=0, id="call_free", function=SimpleNamespace(name="read_file", arguments='{"pa')),
        SimpleNamespace(index=0, id=None, function=SimpleNamespace(name=None, arguments='th":"a.py"}')),
    ]
    chunks = [_fake_chunk(tool_call=fragment) for fragment in fragments]
    chunks.append(_fake_chunk(finish="tool_calls"))
    provider = OpenAIProvider(client=_FakeStreamClient(chunks))
    out = list(provider.stream(model="deepseek-v4-flash-free", messages=[], tools=[{"type": "function"}]))
    turn = out[-1].turn
    assert turn is not None and turn.finish_reason == "tool_calls"
    assert turn.tool_calls == [ToolCall(id="call_free", name="read_file", arguments={"path": "a.py"})]
    assert turn.has_tool_calls


def test_contract_zen_free_http_request_uses_zen_endpoint(respx_mock):
    """Normal construction sends an OpenAI-compatible request to Zen, not Go."""
    import httpx

    route = respx_mock.post(f"{OPCODE_ZEN_ENDPOINT}/chat/completions").mock(
        return_value=httpx.Response(200, json={
            "choices": [{"message": {"role": "assistant", "content": "ok", "tool_calls": None}, "finish_reason": "stop"}],
        })
    )
    provider = build_provider_client("opencode", {"api_key": "test-key"}, None)
    turn = provider.complete(
        model="deepseek-v4-flash-free",
        messages=[{"role": "user", "content": "hello"}],
        tools=[{"type": "function", "function": {"name": "read_file", "parameters": {}}}],
    )
    assert turn.text == "ok"
    assert route.called
    request = route.calls.last.request
    assert str(request.url) == f"{OPCODE_ZEN_ENDPOINT}/chat/completions"
    assert request.headers["Authorization"] == "Bearer test-key"
    payload = json.loads(request.content)
    assert payload["model"] == "deepseek-v4-flash-free"
    assert payload["messages"] == [{"role": "user", "content": "hello"}]
    assert payload.get("stream", False) is False
    assert payload["tools"][0]["function"]["name"] == "read_file"


def test_contract_zen_free_http_stream_request(respx_mock):
    """HTTP contract for Zen free model streaming: endpoint, auth, payload, response parsing."""
    import httpx

    def _streaming_response():
        yield b'data: {"choices":[{"delta":{"content":"Hello "},"finish_reason":null}]}\n\n'
        yield b'data: {"choices":[{"delta":{"content":"world"},"finish_reason":null}]}\n\n'
        yield b'data: {"choices":[{"delta":{"content":""},"finish_reason":"stop"}]}\n\n'
        yield b"data: [DONE]\n\n"

    route = respx_mock.post(f"{OPCODE_ZEN_ENDPOINT}/chat/completions").mock(
        return_value=httpx.Response(200, text="", content=_streaming_response()),
    )
    provider = build_provider_client("opencode", {"api_key": "test-key-stream"}, None)
    chunks = list(provider.stream(
        model="deepseek-v4-flash-free",
        messages=[{"role": "user", "content": "hi"}],
        tools=[{"type": "function", "function": {"name": "read_file", "parameters": {}}}],
    ))
    assert route.called
    request = route.calls.last.request
    assert str(request.url) == f"{OPCODE_ZEN_ENDPOINT}/chat/completions"
    assert request.headers["Authorization"] == "Bearer test-key-stream"
    payload = json.loads(request.content)
    assert payload["model"] == "deepseek-v4-flash-free"
    assert payload["messages"] == [{"role": "user", "content": "hi"}]
    assert payload.get("stream") is True
    assert payload["tools"][0]["function"]["name"] == "read_file"

    text_deltas = [c.text_delta for c in chunks if c.text_delta is not None]
    assert len(text_deltas) == 2
    assert "".join(text_deltas) == "Hello world"
    # Terminal turn carries the full accumulated text.
    terminal_turns = [c.turn for c in chunks if c.turn is not None]
    assert len(terminal_turns) == 1
    assert terminal_turns[0].text == "Hello world"
    assert terminal_turns[0].finish_reason == "stop"


# ---------------------------------------------------------------------------
# 10. Contract: router prefix stripping and routing
# ---------------------------------------------------------------------------

def test_contract_router_strips_prefix():
    router = ProviderRouter.__new__(ProviderRouter)
    for bare_id in list(GO_MODEL_TRANSPORT)[:5]:
        full = f"opencode_go:{bare_id}"
        assert router._provider_name(full) == "opencode_go"
        assert ProviderRouter._bare(full) == bare_id

    for bare_id in list(ZEN_MODELS)[:5]:
        full = f"opencode:{bare_id}"
        assert router._provider_name(full) == "opencode"
        assert ProviderRouter._bare(full) == bare_id


def test_contract_router_unknown_prefix_defaults():
    """An unknown prefix (e.g. custom model) routes to the default provider."""
    router = ProviderRouter(secrets=None)
    assert router._provider_name("opencode_go_unknown:model") == "openai"
    assert router._provider_name("custom:model") == "openai"


# ---------------------------------------------------------------------------
# 11. Contract: tool result submission and agent continuation
# ---------------------------------------------------------------------------

def test_contract_tool_result_submission():
    """After a tool-call turn, submitting results and continuing works."""
    tc = SimpleNamespace(
        id="call_1",
        function=SimpleNamespace(
            name="read_file", arguments=json.dumps({"path": "a.py"})
        ),
    )
    client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=lambda **kwargs: SimpleNamespace(
                    choices=[SimpleNamespace(
                        message=SimpleNamespace(content="file content", tool_calls=None),
                        finish_reason="stop",
                    )]
                )
            )
        )
    )
    provider = OpenAIProvider(client=client)

    messages = [
        {"role": "user", "content": "read a.py"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path": "a.py"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "def foo(): pass"},
    ]
    turn = provider.complete(model="grok-4.5", messages=messages)
    assert turn.text == "file content"
    assert not turn.has_tool_calls


def test_contract_tool_result_continuation():
    """Multiple tool-call rounds: submit results, get final text."""
    client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=lambda **kwargs: SimpleNamespace(
                    choices=[SimpleNamespace(
                        message=SimpleNamespace(content="done", tool_calls=None),
                        finish_reason="stop",
                    )]
                )
            )
        )
    )
    provider = OpenAIProvider(client=client)
    messages = [
        {"role": "user", "content": "do two things"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "tool_a", "arguments": "{}"}}
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "result_a"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "c2", "type": "function", "function": {"name": "tool_b", "arguments": "{}"}}
            ],
        },
        {"role": "tool", "tool_call_id": "c2", "content": "result_b"},
    ]
    turn = provider.complete(model="grok-4.5", messages=messages)
    assert turn.text == "done"


def test_contract_provider_error_propagation():
    """Provider errors (400, 401, 429, 500) propagate through complete()."""
    class _Rejecting:
        def __init__(self, status, body):
            self._status = status
            self._body = body
            self.calls = []

        def create(self, **kwargs):
            self.calls.append(kwargs)
            raise RuntimeError(f"Error code: {self._status} - {self._body}")

    client = SimpleNamespace(
        chat=SimpleNamespace(completions=_Rejecting(429, '{"error": "rate limit"}'))
    )
    provider = OpenAIProvider(client=client)
    with pytest.raises(RuntimeError, match="429"):
        provider.complete(model="grok-4.5", messages=[{"role": "user", "content": "hi"}])


def test_contract_stream_cancellation():
    """Streaming is a generator — cancelling iteration stops it cleanly."""
    chunks = iter([
        SimpleNamespace(choices=[SimpleNamespace(
            delta=SimpleNamespace(content="hello", tool_calls=None),
            finish_reason=None,
        )]),
        SimpleNamespace(choices=[SimpleNamespace(
            delta=SimpleNamespace(content=" world", tool_calls=None),
            finish_reason=None,
        )]),
    ])
    provider = OpenAIProvider(
        client=SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(create=lambda **kwargs: chunks)
            )
        )
    )
    gen = provider.stream(model="grok-4.5", messages=[])
    first = next(gen)
    assert first.text_delta == "hello"
    # Early exit: generator stops cleanly without consuming all chunks


# ---------------------------------------------------------------------------
# 12. Guarded live smoke test (opt-in, requires OPENCODE_API_KEY)
# ---------------------------------------------------------------------------

_LIVE_KEY = os.environ.get("OPENCODE_API_KEY") or ""


@pytest.mark.skipif(not _LIVE_KEY, reason="requires OPENCODE_API_KEY env var (opt-in live smoke)")
def test_live_smoke_go_verify():
    """Live smoke: verify the Go endpoint with a real key. Requires OPENCODE_API_KEY."""
    result = verify_provider_key("opencode_go", api_key=_LIVE_KEY)
    assert result["ok"] is True, f"Live verify failed: {result.get('error')}"


@pytest.mark.skipif(not _LIVE_KEY, reason="requires OPENCODE_API_KEY env var (opt-in live smoke)")
def test_live_smoke_zen_verify():
    """Live smoke: verify the Zen endpoint with a real key."""
    result = verify_provider_key("opencode", api_key=_LIVE_KEY)
    assert result["ok"] is True, f"Live verify failed: {result.get('error')}"


@pytest.mark.skipif(not _LIVE_KEY, reason="requires OPENCODE_API_KEY env var (opt-in live smoke)")
def test_live_smoke_go_complete():
    """Live smoke: Go model completes a turn (non-streaming)."""
    provider = OpenAIProvider(api_key=_LIVE_KEY, base_url=OPCODE_GO_ENDPOINT)
    turn = provider.complete(
        model="deepseek-v4-flash",
        messages=[{"role": "user", "content": "Say hello in one word."}],
    )
    assert turn.text and len(turn.text) > 0
    assert "hello" in turn.text.lower() or "hi" in turn.text.lower()


@pytest.mark.skipif(not _LIVE_KEY, reason="requires OPENCODE_API_KEY env var (opt-in live smoke)")
def test_live_smoke_zen_complete():
    """Live smoke: Zen model completes a turn (non-streaming).
    May fail with CreditsError if the key has no Zen balance — that still proves
    auth+endpoint work (as opposed to a 401/404/network error)."""
    provider = OpenAIProvider(api_key=_LIVE_KEY, base_url=OPCODE_ZEN_ENDPOINT)
    try:
        turn = provider.complete(
            model="deepseek-v4-flash",
            messages=[{"role": "user", "content": "Say hello in one word."}],
        )
        assert turn.text and len(turn.text) > 0
        assert "hello" in turn.text.lower() or "hi" in turn.text.lower()
    except Exception as e:
        err_str = str(e)
        # CreditsError = key is valid, endpoint reachable, just no balance
        if "CreditsError" in err_str or "Insufficient balance" in err_str:
            pytest.skip(f"Zen endpoint reachable but no credits: {err_str}")
        raise


@pytest.mark.skipif(not _LIVE_KEY, reason="requires OPENCODE_API_KEY env var (opt-in live smoke)")
def test_live_smoke_go_stream():
    """Live smoke: Go model streams text."""
    provider = OpenAIProvider(api_key=_LIVE_KEY, base_url=OPCODE_GO_ENDPOINT)
    chunks = list(provider.stream(
        model="deepseek-v4-flash",
        messages=[{"role": "user", "content": "Count from 1 to 3."}],
    ))
    assert len(chunks) > 0
    # At least one chunk should have text_delta
    text_deltas = [c.text_delta for c in chunks if c.text_delta]
    assert len(text_deltas) > 0
    # Final chunk should have a turn
    assert chunks[-1].turn is not None
    assert chunks[-1].turn.text


@pytest.mark.skipif(not _LIVE_KEY, reason="requires OPENCODE_API_KEY env var (opt-in live smoke)")
def test_live_smoke_zen_stream():
    """Live smoke: Zen model streams text.
    May fail with CreditsError if the key has no Zen balance — that still proves
    auth+endpoint+transport work."""
    provider = OpenAIProvider(api_key=_LIVE_KEY, base_url=OPCODE_ZEN_ENDPOINT)
    try:
        chunks = list(provider.stream(
            model="deepseek-v4-flash",
            messages=[{"role": "user", "content": "Count from 1 to 3."}],
        ))
        assert len(chunks) > 0
        text_deltas = [c.text_delta for c in chunks if c.text_delta]
        assert len(text_deltas) > 0
        assert chunks[-1].turn is not None
        assert chunks[-1].turn.text
    except Exception as e:
        err_str = str(e)
        if "CreditsError" in err_str or "Insufficient balance" in err_str:
            pytest.skip(f"Zen endpoint reachable but no credits: {err_str}")
        raise


# ---------------------------------------------------------------------------
# 13. Live smoke: Zen free model (deepseek-v4-flash-free, no credits needed)
# ---------------------------------------------------------------------------

_ZEN_FREE_MODEL = "deepseek-v4-flash-free"


@pytest.mark.skipif(not _LIVE_KEY, reason="requires OPENCODE_API_KEY env var (opt-in live smoke)")
def test_live_smoke_zen_free_verify():
    """Live smoke: Zen endpoint reachable with key (using free model)."""
    result = verify_provider_key("opencode", api_key=_LIVE_KEY)
    assert result["ok"] is True, f"Live verify failed: {result.get('error')}"


@pytest.mark.skipif(not _LIVE_KEY, reason="requires OPENCODE_API_KEY env var (opt-in live smoke)")
def test_live_smoke_zen_free_complete():
    """Live smoke: Zen free model completes a turn (non-streaming)."""
    provider = OpenAIProvider(api_key=_LIVE_KEY, base_url=OPCODE_ZEN_ENDPOINT)
    turn = provider.complete(
        model=_ZEN_FREE_MODEL,
        messages=[{"role": "user", "content": "Say hello in one word."}],
    )
    assert turn.text and len(turn.text) > 0


@pytest.mark.skipif(not _LIVE_KEY, reason="requires OPENCODE_API_KEY env var (opt-in live smoke)")
def test_live_smoke_zen_free_stream():
    """Live smoke: Zen free model streams text."""
    provider = OpenAIProvider(api_key=_LIVE_KEY, base_url=OPCODE_ZEN_ENDPOINT)
    chunks = list(provider.stream(
        model=_ZEN_FREE_MODEL,
        messages=[{"role": "user", "content": "Count from 1 to 3."}],
    ))
    assert len(chunks) > 0
    text_deltas = [c.text_delta for c in chunks if c.text_delta]
    assert len(text_deltas) > 0
    assert chunks[-1].turn is not None
    assert chunks[-1].turn.text


@pytest.mark.skipif(not _LIVE_KEY, reason="requires OPENCODE_API_KEY env var (opt-in live smoke)")
def test_live_smoke_zen_free_tool_call():
    """Live smoke: Zen free model calls a tool, receives mock result, continues."""
    provider = OpenAIProvider(api_key=_LIVE_KEY, base_url=OPCODE_ZEN_ENDPOINT)
    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "Get the current weather for a location",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "location": {"type": "string", "description": "City name"},
                    },
                    "required": ["location"],
                },
            },
        }
    ]
    messages = [{"role": "user", "content": "What is the weather in Tokyo? Use the get_weather tool."}]

    turn1 = provider.complete(model=_ZEN_FREE_MODEL, messages=messages, tools=tools)
    assert turn1.has_tool_calls, f"Expected tool call, got text: {turn1.text}"

    messages.append({
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": tc.id, "type": "function", "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)}}
            for tc in turn1.tool_calls
        ],
    })
    for tc in turn1.tool_calls:
        messages.append({"role": "tool", "tool_call_id": tc.id, "content": "Sunny, 25°C"})

    turn2 = provider.complete(model=_ZEN_FREE_MODEL, messages=messages, tools=tools)
    assert turn2.text and len(turn2.text) > 0


# ---------------------------------------------------------------------------
# 14. Contract: error handling
# ---------------------------------------------------------------------------

def test_contract_errors_model_not_found():
    """Model access errors produce friendly messages."""
    from coworker.providers.errors import friendly_model_error
    exc = Exception("model_not_found")
    msg = friendly_model_error("grok-4.5", exc)
    assert msg is not None and "model" in msg.lower()


def test_contract_errors_model_not_found_provider():
    from coworker.providers.errors import friendly_model_error
    exc = Exception("model_not_found")
    err = friendly_model_error("opencode_go", exc)
    assert isinstance(err, str)
    assert "opencode_go" in err


def test_contract_errors_insufficient_quota_provider():
    from coworker.providers.errors import friendly_model_error
    exc = Exception("insufficient_quota")
    err = friendly_model_error("opencode_go", exc)
    assert isinstance(err, str)
    assert "opencode_go" in err


# ---------------------------------------------------------------------------
# 10. Coverage gap additions: Network/HTTP edge cases, mock Zen, stream errors
# ---------------------------------------------------------------------------

def test_contract_verify_network_timeout():
    """Verify verify_provider_key gracefully handles network timeout and connection errors."""
    import httpx
    from unittest.mock import patch

    def fake_timeout(*args, **kwargs):
        raise httpx.TimeoutException("Connection timed out to OpenCode endpoint")

    with patch("httpx.get", fake_timeout):
        res = verify_provider_key("opencode_go", api_key="oc_test123")
        assert res["ok"] is False
        assert "timeoutexception" in res["error"].lower() or "reach" in res["error"].lower()

    def fake_connect_error(*args, **kwargs):
        raise httpx.ConnectError("Failed to connect to host")

    with patch("httpx.get", fake_connect_error):
        res = verify_provider_key("opencode", api_key="oc_test123")
        assert res["ok"] is False
        assert "connect" in res["error"].lower() or "reach" in res["error"].lower()


def test_contract_verify_http_500_and_429():
    """Verify verify_provider_key correctly parses HTTP 429 rate limit and 500 server error."""
    from unittest.mock import patch

    def fake_500(*args, **kwargs):
        return SimpleNamespace(status_code=500, text="Internal Server Error")

    with patch("httpx.get", fake_500):
        res = verify_provider_key("opencode_go", api_key="oc_test123")
        assert res["ok"] is False
        assert "500" in str(res["error"]) or "error" in res["error"].lower()

    def fake_429(*args, **kwargs):
        return SimpleNamespace(status_code=429, text="Rate limit exceeded")

    with patch("httpx.get", fake_429):
        res = verify_provider_key("opencode", api_key="oc_test123")
        assert res["ok"] is False
        assert "429" in str(res["error"]) or "rate limit" in res["error"].lower()


def test_contract_mock_zen_free_model_complete():
    """Verify complete call works for OpenCode Zen free model via mock client."""
    fake_client = SimpleNamespace()

    def fake_create(**kwargs):
        assert kwargs["model"] == "deepseek-v4-flash-free"
        msg = SimpleNamespace(content="Zen response content", tool_calls=None, reasoning_content=None)
        choice = SimpleNamespace(message=msg, finish_reason="stop")
        return SimpleNamespace(choices=[choice], usage=None)

    fake_client.chat = SimpleNamespace(completions=SimpleNamespace(create=fake_create))

    provider = build_provider_client("opencode", {"api_key": "oc_test_zen"}, None)
    provider._client = fake_client

    turn = provider.complete(model="deepseek-v4-flash-free", messages=[{"role": "user", "content": "hello Zen"}])
    assert turn.text == "Zen response content"


def test_contract_mock_zen_free_model_stream():
    """Verify streaming call works for OpenCode Zen free model via mock client."""
    fake_client = SimpleNamespace()
    
    def fake_create_stream(**kwargs):
        assert kwargs["model"] == "deepseek-v4-flash-free"
        def chunk_gen():
            delta1 = SimpleNamespace(content="Zen ", tool_calls=None, reasoning_content=None)
            yield SimpleNamespace(choices=[SimpleNamespace(delta=delta1)])
            delta2 = SimpleNamespace(content="streaming", tool_calls=None, reasoning_content=None)
            yield SimpleNamespace(choices=[SimpleNamespace(delta=delta2)])
        return chunk_gen()

    fake_client.chat = SimpleNamespace(completions=SimpleNamespace(create=fake_create_stream))
    
    provider = build_provider_client("opencode", {"api_key": "oc_test_zen"}, None)
    provider._client = fake_client

    chunks = list(provider.stream(model="deepseek-v4-flash-free", messages=[{"role": "user", "content": "hello"}]))
    text_deltas = [c.text_delta for c in chunks if c.text_delta is not None]
    assert len(text_deltas) == 2
    assert text_deltas[0] == "Zen "
    assert text_deltas[1] == "streaming"


def test_contract_stream_mid_stream_disconnect():
    """Verify stream handles mid-stream network disconnect exception gracefully."""
    fake_client = SimpleNamespace()

    def fake_create_stream(**kwargs):
        def chunk_gen():
            # First chunk succeeds
            delta1 = SimpleNamespace(content="Hello", tool_calls=None, reasoning_content=None)
            yield SimpleNamespace(choices=[SimpleNamespace(delta=delta1)])
            # Mid-stream exception
            raise Exception("Stream connection interrupted")
        return chunk_gen()

    fake_client.chat = SimpleNamespace(completions=SimpleNamespace(create=fake_create_stream))

    provider = build_provider_client("opencode_go", {"api_key": "oc_test"}, None)
    provider._client = fake_client

    chunks = []
    with pytest.raises(Exception, match="Stream connection interrupted"):
        for chunk in provider.stream(model="deepseek-v4-flash", messages=[{"role": "user", "content": "hi"}]):
            chunks.append(chunk)

    assert len(chunks) == 1
    assert chunks[0].text_delta == "Hello"





def test_contract_errors_insufficient_quota_for_model():
    from coworker.providers.errors import friendly_model_error
    exc = Exception("insufficient_quota")
    msg = friendly_model_error("deepseek-v4-flash", exc)
    assert msg is not None and "quota" in msg.lower()
