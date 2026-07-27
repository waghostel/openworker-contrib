# OpenCode Go / Zen implementation follow-up plan

Status: in progress — Zen contract verified via live free-model smoke tests (2026-07-27)
Target branch: `dev`
Repository: `openworker-private`

## Objective

Finish and validate the existing OpenCode Go / Zen implementation against the real upstream API contract, while preserving existing provider behavior and ensuring one securely managed `OPENCODE_API_KEY` is shared by both provider entries.

## Current baseline

- Provider registry, routing, model matrix, settings integration, and shared GUI wiring are already present in the working tree.
- The implementation currently assumes OpenAI-compatible endpoints and verifies credentials with `GET <endpoint>/models`.
- Existing tests cover structural behavior, but not the real OpenCode request/stream/tool contract or the complete GUI flows.
- Preserve all current user changes; do not reset or discard modified files, `.codegraph/`, `reports/`, or `temp/` artifacts.

## Plan

### 1. Establish the verified OpenCode contract

- [x] Go base URL: `https://api.opencode.ai/zen/go/v1` — confirmed via live smoke tests (complete, stream, tool call).
- [x] Zen base URL: `https://api.opencode.ai/zen/v1` — confirmed via live free-model smoke tests (complete, stream, tool call).
- [x] Authentication: `Authorization: Bearer <OPENCODE_API_KEY>` header — confirmed.
- [x] Zen free model `deepseek-v4-flash-free`: completion ✅, streaming ✅, tool call ✅ verified live.
- [ ] Zen paid-model acceptance — pending credits top-up.
- [ ] Record the verified model-to-transport mapping and Go/Zen overlap in a repository-local design note or test fixture.
- [ ] Mark unavailable or unverified advertised models explicitly rather than silently substituting IDs.

### 2. Reconcile provider construction with the contract

- Update `coworker/providers/registry.py` and provider clients to match verified endpoints and transport behavior.
- Keep native OpenAI and Anthropic defaults unchanged.
- Add or retain `base_url` support only where required, with tests for endpoint normalization and authentication headers.
- Verify router prefixes strip `opencode_go:` and `opencode:` before SDK requests while preserving arbitrary custom model IDs.
- Verify provider-client cache invalidation after key or endpoint changes.

### 3. Centralize shared secret handling

- Trace the existing `SecretStore` and provider credential abstractions in `coworker/server/manager.py` and related helpers.
- Replace duplicated Go/Zen secret records with one canonical `OPENCODE_API_KEY` value or shared credential reference.
- Ensure saving through either provider updates shared configured/source/last-used state for both entries.
- Ensure removal through either provider clears the shared secret and both configured states.
- Confirm environment-variable precedence and never include the key in API responses, logs, tests, reports, or error messages.

### 4. Validate and harden the catalog

- Update `coworker/providers/matrix.py` and `capabilities.py` using the verified model metadata.
- Keep all verified Go models selectable and expose only verified Go/Zen overlap models under Zen.
- Use conservative capability flags for vision, PDF, parallel tools, and reasoning.
- Add a fixture-driven completeness test that fails when a required verified Go model is absent or has the wrong slug.
- Add a test that rejects accidental Zen-only exposure.

### 5. Complete backend verification tests

- Add mocked contract tests for authentication, endpoint paths, request payloads, model IDs, and verification behavior.
- Test success, authentication failure, malformed responses, rate limits, and provider transport errors.
- Test shared-key save/remove/configured/source/last-used behavior through both provider entries.
- Test no secret leakage in responses and captured logs.

### 6. Test the full agent path

- Add OpenCode-specific tests for streamed text and reasoning fields.
- Add streamed tool-call accumulation tests, tool result submission, and continuation after tool execution.
- Test provider errors and cancellation behavior through the normal agent loop.
- Add guarded live smoke tests using `OPENCODE_API_KEY`; keep them opt-in and never require a paid key in default CI.

### 7. Complete GUI coverage

- Verify shared provider setup renders both OpenCode Go and Zen entries with correct labels, links, and model groups.
- Add or update GUI tests for saving one key, both groups becoming configured, removing the key, and selecting one Go and one Zen model.
- Verify onboarding, configured-provider filtering, model switching, custom model behavior, and secret masking.
- Keep provider-specific UI logic minimal by continuing to use shared components.

### 8. Run validation and review the change boundary

- Run targeted Python provider/settings tests first.
- Run targeted GUI unit/e2e tests using the repository’s documented commands.
- Run the broader test suite and type/lint/build checks when targeted tests pass.
- Inspect `git diff`, status, and generated artifacts; exclude `.codegraph/`, `reports/`, `temp/`, caches, secrets, and live responses from commits.
- Ask `@review` to re-review the implementation against this plan and the acceptance criteria.

## Acceptance criteria

- OpenCode Go and Zen endpoints, model slugs, authentication, streaming, tools, reasoning, and verification behavior are backed by documented or fixture-based contract evidence.
- One `OPENCODE_API_KEY` is shared securely by both provider entries without duplicate persisted secret values or leakage.
- Every verified Go model is selectable; Zen exposes only verified overlap models.
- Go and Zen pass mocked completion, streaming, tool-call, error, and agent-continuation tests.
- GUI tests cover render, save, shared configured state, remove, and model selection.
- Existing OpenAI, Anthropic, and other provider tests remain green.
- No API keys, live responses, generated databases, logs, or temporary artifacts are committed.

## Files likely to change

- `coworker/providers/registry.py`
- `coworker/providers/openai_provider.py`
- `coworker/providers/anthropic_provider.py` (only if contract requires it)
- `coworker/providers/router.py`
- `coworker/providers/matrix.py`
- `coworker/providers/capabilities.py`
- `coworker/server/manager.py` and credential helpers
- `surfaces/gui/src/providers/ProviderSetup.tsx`
- GUI provider assets/types and relevant tests
- Python and GUI test files
