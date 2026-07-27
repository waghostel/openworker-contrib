# Test Coverage Report: OpenWorker — OpenCode Go/Zen Integration

> **Analysis Date:** 2026-07-25
> **Scope:** Both (Backend + Frontend) | **Method:** Static file mapping (no runtime coverage tools configured)
> **Project Path:** `C:\Users\Cheney\Documents\Github\openworker-private`
> **Evaluation Target:** [TODO/opencode-go-zen-integration-plan.md](TODO/opencode-go-zen-integration-plan.md)

---

## Executive Summary

| Metric | Value |
|--------|-------|
| **Overall File Coverage** | 22.2% |
| **Total Source Files** | 176 |
| **Files With Tests** | 39 |
| **Untested Files** | 137 |
| **Total Test Files** | 91 |
| **Opencode Integration Files** | 13 tracked, 1 tested (7.7%) |
| **Critical Gaps (P0)** | 9 |
| **Runtime Coverage Tooling** | Not configured (`pytest-cov` absent; `vitest` present but no `--coverage` configured) |

> [!WARNING]
> File-level **static** coverage only — measures whether a corresponding test file exists.
> Line/branch coverage data is unavailable because `pytest-cov` is not installed and vitest coverage reporters are not configured.

---

## Coverage Breakdown

### Backend (Python / pytest)

| Metric | Value |
|--------|-------|
| Source Root | `coworker/` |
| Test Root | `tests/` |
| Source Files | 104 |
| Tested Files | 29 (27.9%) |
| Untested Files | 75 |
| Total Test Files | 79 |

**Test Type Distribution (heuristic):**

| Type | Count |
|------|-------|
| unit | 75 |
| integration | 2 |
| e2e | 2 |

### Frontend (TypeScript / React + Vitest)

| Metric | Value |
|--------|-------|
| Source Root | `surfaces/gui/src/` |
| Test Framework | Vitest |
| Source Files | 72 |
| Tested Files | 10 (13.9%) |
| Untested Files | 62 |
| Total Test Files | 12 |

---

## Opencode Integration — Targeted Gap Analysis

The plan identifies 13 files in the change boundary. Their test status:

### Backend — Providers Layer

| File | Has Test? | Notes |
|------|-----------|-------|
| `coworker/providers/registry.py` | ❌ | `build_provider_client`, provider descriptors — uncovered |
| `coworker/providers/openai_provider.py` | ❌ | No dedicated test file (but `test_providers.py` and `test_provider_router.py` cover some OpenAI surface) |
| `coworker/providers/anthropic_provider.py` | ✅ | `test_anthropic_provider.py` (684 lines, thorough) |
| `coworker/providers/matrix.py` | ❌ | Model matrix — uncovered |
| `coworker/providers/capabilities.py` | ❌ | Capability flags — uncovered |
| `coworker/providers/router.py` | ❌ | No dedicated test (but `test_provider_router.py` covers some routing) |
| `coworker/providers/errors.py` | ❌ | Error types — uncovered |
| `coworker/server/manager.py` | ❌ | SessionManager — uncovered |
| `coworker/server/app.py` | ❌ | FastAPI app — uncovered (but `test_server.py` covers the endpoint) |

### Frontend — GUI Layer

| File | Has Test? | Notes |
|------|-----------|-------|
| `surfaces/gui/src/providers/ProviderSetup.tsx` | ❌ | Core provider setup form — uncovered |
| `surfaces/gui/src/components/SettingsView.tsx` | ❌ | Settings UI — uncovered |
| `surfaces/gui/src/components/ManageTabs.tsx` | ❌ | Provider management tabs — uncovered |
| `surfaces/gui/src/components/ModelChecklist.tsx` | ❌ | Model selection checklist — uncovered |

---

## Untested Files (Opencode-Relevant Subset)

### Backend — P0 Gaps

All provider-layer files are untested at the file level. The most critical:

| File | Risk | Needed Test Type |
|------|------|------------------|
| `coworker/providers/registry.py` | New provider descriptors + shared key resolution | unit + integration |
| `coworker/providers/matrix.py` | Model mapping, capability flags for Go/Zen | unit |
| `coworker/providers/capabilities.py` | Capability lookup logic | unit |
| `coworker/providers/openai_provider.py` | OpenAI-compatible transport (base_url, streaming, tool calls) | integration |
| `coworker/providers/router.py` | Prefix routing, stripping, caching | unit |
| `coworker/providers/errors.py` | Error handling, user-facing messages | unit |
| `coworker/server/manager.py` | `get_providers`, `set_provider`, `remove_provider` | integration |
| `coworker/server/app.py` | REST endpoints for provider settings | integration |

### Frontend — P0 Gaps

| File | Risk | Needed Test Type |
|------|------|------------------|
| `ProviderSetup.tsx` | Key entry, save/remove, validation UX | component (RTL) |
| `SettingsView.tsx` | Provider settings panel, configured state | component (RTL) |
| `ManageTabs.tsx` | Provider tab management | component (RTL) |
| `ModelChecklist.tsx` | Model selection/checklist interaction | component (RTL) |

---

## Improvement Suggestions

### P0 — Critical (Fix First)

1. **`coworker/providers/registry.py`** — Add tests for `build_provider_client` with new `opencode`/`opencode_go` descriptors, shared `OPENCODE_API_KEY` resolution, and lazy construction. Missing this blocks provider routing entirely. *(suggested: `unit + integration`)*

2. **`coworker/providers/matrix.py`** + **`capabilities.py`** — Add tests for the full Go model matrix, Go/Zen overlap filtering, and conservative capability flags. A catalog completeness test (as required by the plan) belongs here. *(suggested: `unit`)*

3. **`coworker/providers/openai_provider.py`** — Add tests for configurable `base_url` passthrough (already used by Ollama, must work for OpenCode), streaming tool-call accumulation, reasoning-field tolerance, and provider-side retries. *(suggested: `unit + integration`)*

4. **`coworker/providers/router.py`** — Add tests for `opencode_go:` and `opencode_zen:` prefix routing, model-id stripping, and shared-key lookup via SessionManager. *(suggested: `unit`)*

5. **`coworker/server/manager.py`** — Add tests for `get_providers()` returning both Go and Zen with the shared key descriptor, `remove_provider` clearing both, and cache invalidation. *(suggested: `integration`)*

6. **`surfaces/gui/src/providers/ProviderSetup.tsx`** — Add RTL tests for rendering both provider forms, key save/remove, validation, and configured-state display. *(suggested: `component`)*

### P1 — High Priority

7. **`surfaces/gui/src/components/SettingsView.tsx`** — Add tests for rendering OpenCode Go/Zen entries, grouped labels, and model picker integration. *(suggested: `component`)*

8. **`surfaces/gui/src/components/ManageTabs.tsx`** + **`ModelChecklist.tsx`** — Add tests for provider tab filtering and model checklist with OpenCode entries. *(suggested: `component`)*

9. **`coworker/server/app.py`** — Add REST endpoint tests for provider CRUD with OpenCode-specific behavior. *(suggested: `integration`)*

### P2 — Medium Priority

10. **`coworker/providers/errors.py`** — Add unit tests for error types and user-facing messages. *(suggested: `unit`)*

---

## Existing Tests That Provide Partial Coverage

The following existing test files already guard adjacent surface areas. They significantly reduce risk even though the plan's specific files are untested:

| Existing Test | Covers | Opencode Relevance |
|---------------|--------|-------------------|
| `test_providers.py` | `OpenAIProvider.complete()`, tool calls, streaming | Reusable for OpenAI-compatible OpenCode transport |
| `test_anthropic_provider.py` | `AnthropicProvider` message/tool conversion, thinking sidecar | Reusable for Anthropic-compatible OpenCode models |
| `test_provider_router.py` | Router routing, base_url passthrough, caching | Tests must be extended for new prefixes |
| `test_provider_verify.py` | Key detection, `verify_provider_key` request shape | Must add `opencode` provider key verification |
| `test_server.py` | REST endpoint behavior, SessionManager integration | Extend for OpenCode provider CRUD |
| `test_settings.py` | `resolve_api_key` env vs store precedence | Must add `OPENCODE_API_KEY` test cases |

---

## Recommended Next Steps

1. **Install runtime coverage tools** — Add `pytest-cov` to `pyproject.toml` dependencies (`dev` group), configure vitest coverage reporters in `vitest.config.ts`
2. **Address P0 gaps in order:**
   - Start with `registry.py` + `matrix.py` (unit tests — no network, fast feedback)
   - Add `openai_provider.py` and `router.py` tests for OpenAI-compatible OpenCode transport
   - Add `manager.py` + `app.py` integration tests
   - Finish with frontend component tests for `ProviderSetup`, `SettingsView`, `ManageTabs`, `ModelChecklist`
3. **Extend existing gate tests** (`test_provider_verify.py`, `test_settings.py`, `test_provider_router.py`) to cover OpenCode-specific key resolution and prefix routing
4. **Add catalog completeness test** (required by the plan) that fails when a required Go model is missing from `matrix.py`
5. **Add live-smoke-test guard** under an explicit `OPENCODE_API_KEY` env check (key never committed)

---

## Runtime Coverage Commands

```bash
# Install pytest-cov first
uv add --dev pytest-cov

# Backend — line-level coverage
uv run pytest tests/ --cov=coworker --cov-report=html --cov-report=term-missing -q

# Frontend — component coverage (requires vitest coverage config)
cd surfaces\gui
npx vitest run --coverage --coverageReporter=json-summary
```

---

*Report generated by the `diagnose-test-coverage` skill via static file analysis.*
