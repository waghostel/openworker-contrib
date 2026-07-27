# OpenCode Zen Free Model Test Hardening Plan

Status: implemented
Target branch: `dev`

## Objective

Strengthen automated coverage for Zen Free models across streaming completion, tool calls, endpoint construction, authentication, and request payloads without depending on live credits or temporary upstream availability.

## Work items

### 1. Strengthen free-model streaming assertions

- Use `deepseek-v4-flash-free` in the mocked streaming path.
- Assert individual text deltas and their complete concatenation.
- Assert the terminal `AssistantTurn` exists and contains the full accumulated text.
- Assert the expected finish reason where the provider contract exposes it.
- Preserve the existing terminal-chunk behavior rather than assuming only text chunks are emitted.

### 2. Add a free-model mocked tool-call test

- Build a mocked streamed tool-call response using the free model ID.
- Verify tool-call fragment accumulation, function name, call ID, and JSON arguments.
- Verify the resulting `AssistantTurn.tool_calls` structure is usable by the normal agent loop.
- Reuse existing Go/Zen tool-call fixtures and conventions; do not add live dependencies.

### 3. Add HTTP-level Zen contract coverage

- Use the repository's existing HTTP mocking approach (`respx`, `httpx.MockTransport`, or the established local pattern).
- Exercise the real provider construction path rather than replacing the provider client after construction.
- Assert the request is sent to:
  `https://opencode.ai/zen/v1/chat/completions`
- Assert `Authorization: Bearer <test-key>` is present and no secret is leaked in assertions or output.
- Assert the request body contains `deepseek-v4-flash-free`, OpenAI-compatible messages, and correct stream/tool flags for the tested path.
- Add a non-streaming or streaming request case as appropriate, while keeping the test deterministic.
- Ensure the Go endpoint is not accidentally used by the Zen provider.

### 4. Validate and review

- Run the focused tests in `tests/test_opencode_contract.py` first.
- Run `tests/test_providers.py` and `tests/test_provider_router.py`.
- Inspect the diff for unrelated changes and secret leakage.
- Update this plan status to implemented after all targeted tests pass.
- Record any pre-existing warnings or failures separately.

## Acceptance criteria

- Free streaming test validates deltas, final turn, accumulated text, and finish reason.
- Free tool-call test validates streamed accumulation and final tool-call structure.
- HTTP contract test validates Zen endpoint, bearer authentication, model ID, and payload shape through normal provider construction.
- No test requires Zen balance or live upstream availability.
- Existing OpenCode Go, paid Zen, and unrelated provider tests remain green.

## Expected change boundary

- `tests/test_opencode_contract.py`
- Possibly existing test fixtures/helpers only if required by the repository's established HTTP mocking pattern
- This plan file
