# Test Coverage Report: Codex OAuth Provider

> **Analysis Date:** 2026-08-01
> **Scope:** Codex OAuth backend | **Method:** Runtime coverage with pytest-cov
> **Project Path:** `C:/Users/Cheney/Documents/Github/openworker-private-codex-oauth-provider`

## Executive Summary

The targeted Codex provider/auth/router/server suite passed **273 tests**. Runtime line coverage for the selected modules is **76%**.

| Module | Statements | Coverage |
|---|---:|---:|
| `codex_auth.py` | 366 | 84% |
| `codex_provider.py` | 526 | 86% |
| `registry.py` | 278 | 42% |
| `router.py` | 57 | 93% |
| **Total** | **1,227** | **76%** |

The full `--source=coworker` report is **46%** across 16,040 statements.
`coworker/server/app.py` is **60%** and `coworker/server/manager.py` is **46%**.

The `pytest-cov` plugin path is unreliable in the current global environment: it can fail during collection with `KeyError: 'pydantic.root_model'` while importing `mcp` through `aisuite`. The stable workaround is the coverage CLI (`python -m coverage run -m pytest`), which completed the relevant suite and produced valid line coverage.

## Assessment

- **Strong:** Responses mapping, streaming, tool calls, refresh coordination, token redaction, and routing have meaningful automated coverage.
- **Partial:** Registry coverage is low because the module contains many unrelated provider descriptors; Codex-specific descriptor paths should be measured separately.
- **Missing:** No runtime coverage proves a real Responses endpoint, entitlement-dependent model catalog, or live refresh/expiry behavior.
- **Operational:** Keep using the coverage CLI until the repository has a pinned/clean environment where `pytest-cov` is stable.

## Prioritized Gaps

### P0

- Run the server/auth route suite in a clean, repository-compatible environment and collect coverage for `coworker.server.app`.
- Perform an opt-in live smoke test with a test account: login, text response, read-only tool, approval tool, second model turn, and refresh/expiry path.

### P1

- Add focused tests for Codex registry descriptor construction, experimental/provisional metadata, configured/readiness, and model selection instead of relying on the full registry file percentage.
- Add negative tests for every supported Responses event variant that remains uncovered in `codex_provider.py`.

### P2

- Add branch coverage for malformed OAuth callback and transport error paths.
- Add explicit tests for image/file input mapping if those capabilities remain in the supported contract.

## Reproduction

```powershell
python -m coverage erase
python -m coverage run --source=coworker -m pytest `
  tests/test_codex_provider.py tests/test_provider_router.py tests/test_server.py -q
python -m coverage report -m
```

Generated artifacts are stored under `temp/` and are not part of the report.
