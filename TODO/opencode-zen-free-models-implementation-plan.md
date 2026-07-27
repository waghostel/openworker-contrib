# OpenCode Zen Free Models Implementation Plan

Status: ✅ implemented, review findings resolved (2026-07-27)
Target branch: `dev`
Repository: `openworker-private`

## Objective

Expose OpenCode Zen's currently documented free models in OpenWorker's model catalog and validate that they route through the existing Zen OpenAI-compatible endpoint without requiring Go subscription credits or Zen balance.

## Scope and verified contract

The official Zen documentation lists these temporarily free models, all using `https://opencode.ai/zen/v1/chat/completions` and OpenAI-compatible transport:

- `big-pickle`
- `deepseek-v4-flash-free`
- `mimo-v2.5-free`
- `laguna-s-2.1-free`
- `ling-3.0-flash-free`
- `north-mini-code-free`
- `nemotron-3-ultra-free`

These are Zen-only models and must not be added to the OpenCode Go catalog. Their availability is time-limited and may change upstream.

## Implementation steps

### 1. Extend the provider contract catalog

- Add a dedicated `ZEN_FREE_MODELS` collection in `coworker/providers/opencode_contract.py`.
- Keep it separate from `GO_MODEL_TRANSPORT` and the paid Go/Zen-overlap `ZEN_MODELS` invariant.
- Add the free model IDs to the OpenAI-compatible transport mapping used by Zen request construction, without implying Go availability.
- Add comments recording the documentation date, temporary availability, and privacy caveats from the upstream page.

### 2. Add free models to the curated matrix

- Add `opencode:<model-id>` entries to `coworker/providers/matrix.py` for all seven free IDs.
- Use explicit labels such as `DeepSeek V4 Flash Free · OpenCode Zen (Free)` so the picker clearly distinguishes them from paid models.
- Preserve the existing paid Zen entries and do not add free entries under `opencode_go:`.
- Ensure `models_for_provider("opencode")` automatically returns both paid and free Zen entries.

### 3. Confirm routing and capabilities need no structural change

> **Note on bare ID routing:** Free models (like all OpenCode models) require the `opencode:` prefix in the routed ID (e.g., `opencode:deepseek-v4-flash-free`). A bare ID such as `deepseek-v4-flash-free` without a provider prefix routes to the default OpenAI provider, which will fail since the model only exists on the OpenCode Zen endpoint. The `models_for_provider("opencode")` helper returns bare IDs (prefix stripped), and the `model_labels()` map uses full routed IDs — callers must prepend the `opencode:` prefix or route through the `ProviderRouter`.

- Verify the existing `opencode` provider builder continues to use `OPCODE_ZEN_ENDPOINT`.
- Verify router prefix stripping sends only the bare free model ID to the SDK.
- Reuse the existing conservative Zen capabilities: tools, parallel tool calls, and streaming; no vision/PDF claims unless separately verified.
- Do not change GUI components if the shared matrix/label path automatically exposes the new entries.

### 4. Update and expand tests

- Update catalog tests that currently require every Zen model to also exist in the Go catalog.
- Add assertions that every documented free ID exists in `ZEN_FREE_MODELS` and the Zen matrix.
- Assert free IDs are absent from `GO_MODEL_TRANSPORT` and `models_for_provider("opencode_go")`.
- Assert labels identify the models as Free and provider routing strips `opencode:` correctly.
- Add mocked request coverage confirming a free model uses the Zen endpoint, bearer authentication, OpenAI-compatible chat completion payload, streaming, and tool-call behavior through the existing provider path.
- Keep live acceptance tests opt-in via `OPENCODE_API_KEY`; do not make CI depend on temporary upstream free-model availability.

### 5. Validate and review

- Run targeted OpenCode contract/provider/router tests first.
- Run the GUI/provider model-picker tests if present, confirming no special GUI code is required.
- Run the broader relevant Python test suite after targeted tests pass.
- Inspect `git diff` and `git status`; preserve existing user modifications and exclude secrets, live responses, caches, `.codegraph/`, `reports/`, and `temp/` artifacts.
- If a guarded live smoke test is run, verify at least one free model and record only pass/fail evidence, never the API key or response content.

## Acceptance criteria

- All seven models from the documented Zen free-model list are selectable under `opencode:`.
- Free models are visibly labeled as Free in the model picker.
- No free model appears under `opencode_go:`.
- Requests use the existing Zen endpoint and shared `OPENCODE_API_KEY` handling.
- Catalog, routing, request-contract, and capability tests pass.
- No Zen balance is required for the mocked/default test path.
- Existing OpenCode Go, paid Zen, and unrelated provider behavior remains unchanged.

## Risks and follow-ups

- Upstream marks these models as available for a limited time; the catalog may need periodic refresh or dynamic `/models` metadata in the future.
- Some free models have non-zero data-retention/training caveats. The UI currently has no privacy-warning field; document this limitation or add a warning only if product requirements call for it.
- `big-pickle` is described as a stealth model and may have less stable metadata; treat its absence from a future upstream `/models` response as a catalog refresh issue rather than silently substituting another ID.

## Expected change boundary

- `coworker/providers/opencode_contract.py`
- `coworker/providers/matrix.py`
- `tests/test_opencode_contract.py`
- `tests/test_providers.py`
- Possibly `tests/test_provider_router.py` or an existing OpenCode contract fixture if targeted routing coverage is missing
