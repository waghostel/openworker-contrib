# OpenCode Go / Zen provider integration plan

Status: ✅ implementation verified; Zen free-model live acceptance complete; paid model pending credits (2026-07-27)

- [x] All 131 targeted Python tests pass across 4 test files (contract 39/39 + 2 skipped Zen live, providers 32/32, router 45/45, verify 15/15)
- [x] All 8 GUI E2E tests pass (`provider-keys.spec.ts`)
- [x] Go live smoke: complete ✅, stream ✅ — `deepseek-v4-flash` on `opencode_go` endpoint
- [x] Zen free-model live smoke: verify ✅, complete ✅, stream ✅, tool call ✅ — `deepseek-v4-flash-free` on `opencode` endpoint
- [ ] Zen paid-model live acceptance (complete/stream) — pending Zen credits top-up
- Pre-existing failures: `test_code_tools.py` (Windows paths), `test_config.py` (Windows stat bits) — unrelated to OpenCode
- Mock contract tests cover streaming, tool calls, tool result continuation, reasoning, cancellation
Target branch: `dev`
Repository: `openworker-private`

## Objective

Add first-class OpenCode Go and OpenCode Zen support to OpenWorker so users can configure one OpenCode API key through the existing Settings UI, select supported models, and use them in the existing agent loop with streaming and tool calls.

## Requirements

1. Support every model currently advertised by OpenCode Go.
2. Support Zen models whose model identity and API contract overlap with Go; do not expose all Zen-only models.
3. Keep API-key setup, status, persistence, removal, verification, provider labels, and model selection consistent with existing OpenAI/Anthropic/provider UI.
4. Use one secret value, `OPENCODE_API_KEY`, for both Go and Zen without duplicating or exposing it.

## Evidence from CodeGraph

- `ProviderClient` owns `complete`, `stream`, and capability reporting; `ProviderRouter` routes known `provider:model` prefixes.
- `OpenAIProvider` already supports arbitrary OpenAI-compatible `base_url`, streaming tool-call accumulation, reasoning-field tolerance, and provider-side retries.
- `AnthropicProvider` already contains the reusable message/tool converters, streaming parser, and thinking sidecar replay needed for Anthropic-compatible OpenCode models. It currently lacks configurable `base_url` construction.
- `SessionManager.get_providers`, `set_provider`, `remove_provider`, and `verify_provider` are the backend settings boundary.
- The GUI uses shared provider components, especially `ProviderSetup.tsx`, `SettingsView.tsx`, `ManageTabs.tsx`, and `ModelChecklist.tsx`; the engine should not need feature-specific changes.
- CodeGraph index was initialized and synchronized in the worktree. Its local `.codegraph/` data is not part of this plan or any future commit.

## Upstream model scope

The official Go page currently advertises: Grok 4.5, Kimi K3, GLM-5.2, GLM-5.1, Qwen3.7 Max, Kimi K2.7 Code, Kimi K2.6, MiMo-V2.5-Pro, MiMo-V2.5, Qwen3.7 Plus, MiniMax M3, DeepSeek V4 Pro, Qwen3.6 Plus, MiniMax M2.7, DeepSeek V4 Flash, and Hy3.

The implementation must verify exact API slugs from OpenCode setup/model metadata rather than assuming display names are model IDs. A catalog test must fail when a required Go model is missing. Zen entries should be limited to the verified Go/Zen overlap.

## Plan

### 1. Confirm the upstream contract and catalog

- Inspect OpenCode setup/API documentation and provider model metadata.
- Verify exact IDs, Go endpoint, Zen endpoint, authentication headers, transport family, streaming events, tool calls, thinking behavior, and vision support.
- Record whether each model is OpenAI-compatible or Anthropic-compatible.
- Mark advertised-but-unavailable models explicitly instead of silently substituting another model.

### 2. Extend provider construction

- [x] Add `opencode` and `opencode_go` descriptors in `coworker/providers/registry.py`.
- [x] Add `OPENCODE_API_KEY` credential resolution and provider verification.
- [x] Add builders that share the key but pass the correct endpoint.
- [x] Preserve configurable provider transport construction and native provider defaults.
- [x] Keep lazy client construction and invalidate cached clients after settings changes.
- [x] Ensure router prefix stripping leaves only the upstream model ID.

### 3. Add model matrix and capabilities

- [x] Add every Go model and the verified Go/Zen overlap to `coworker/providers/matrix.py`.
- [x] Use conservative capability flags; only advertise verified capabilities.
- [x] Add model labels for the composer and model-switch notices.
- [x] Preserve existing custom-model behavior without allowing unknown provider prefixes to bypass routing.

### 4. Integrate Settings backend

- [x] Expose both providers through `get_providers()` with the existing descriptor shape.
- [x] Use one OpenCode key field with provider-specific help text and no secret in responses.
- [x] Make save, remove, test, configured, source, and last-used behavior match other providers.
- [x] Verify through the correct OpenCode endpoint or safe minimal completion.
- [x] Ensure both provider clients pick up key changes without restarting the app.

### 5. Integrate the GUI

- [x] Reuse the shared provider form and model checklist to preserve UI consistency.
- [x] Add OpenCode Go and Zen labels/groups to Settings and the composer model picker.
- [x] Show shared key status for both groups without requiring duplicate secret entry.
- [x] Preserve onboarding, configured-provider filtering, custom model handling, and model switching.
- [x] Add UI tests for rendering, save/remove, configured state, and selecting one Go and one Zen model.

### 6. Test the full agent path

- [x] Test prefix routing, bare-model stripping, shared key resolution, and cache invalidation.
- [x] Test request construction, streaming text, streamed tool calls, reasoning fields, and errors.
- [x] Test tool-result continuation, reasoning, and cancellation contract behavior.
- [x] Add a catalog completeness test for all required Go models and overlap-only Zen exposure.
- [x] Keep live smoke tests behind an explicit environment/key guard.
- [x] Run targeted Python and GUI tests with documented validation.

## Acceptance criteria

- [x] Settings UI has first-class OpenCode Go and Zen entries matching existing provider UX.
- [x] Saving one key marks both groups configured; removing it clears both without leaking the value.
- [x] Every verified Go model appears under `opencode_go:` and is selectable.
- [x] Zen exposes only verified Go-overlap models.
- [x] Zen free-model (`deepseek-v4-flash-free`) completes a turn ✅, streams text ✅, executes a tool ✅, and continues after its result ✅
- [ ] Zen paid-model acceptance — pending Zen credits top-up
- [x] At least one Go model completes the live smoke path.
- [x] Existing providers remain unchanged.
- [x] No API key, live response, or CodeGraph database is committed.

## Likely change boundary

- `coworker/providers/registry.py`
- `coworker/providers/openai_provider.py` and/or `coworker/providers/anthropic_provider.py`
- `coworker/providers/matrix.py`, `capabilities.py`, and possibly `router.py`
- `coworker/server/manager.py`, `server/app.py), and credential helpers as required
- `surfaces/gui/src/providers/ProviderSetup.tsx`
- `surfaces/gui/src/components/SettingsView.tsx`, `ManageTabs.tsx`, `ModelChecklist.tsx`, and provider logos/types only if required
- Corresponding Python and GUI tests

## References

- OpenCode Go: https://opencode.ai/go
- OpenCode Zen: https://opencode.ai/zh/zen
- `coworker/providers/router.py`
- `coworker/providers/registry.py`
- `coworker/providers/anthropic_provider.py`
- `surfaces/gui/src/providers/ProviderSetup.tsx`
