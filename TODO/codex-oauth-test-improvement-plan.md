# Codex OAuth Test Improvement Plan

## Objective

Raise confidence in the Codex OAuth provider without making the real OAuth
flow part of ordinary CI. Keep credentials out of fixtures, logs, reports, and
pull requests.

## Current Baseline

The targeted runtime coverage run currently reports:

| Module | Coverage |
|---|---:|
| `codex_auth.py` | 80% |
| `codex_provider.py` | 86% |
| `registry.py` | 42% |
| `router.py` | 93% |
| **Targeted total** | **75%** |

The targeted suite passes 205 tests. The `pytest-cov` plugin path can fail
during collection in the current global environment with
`KeyError: 'pydantic.root_model'` while importing `mcp` through `aisuite`.
The stable coverage command is:

```powershell
python -m coverage erase
python -m coverage run --source=coworker -m pytest tests/test_codex_provider.py tests/test_provider_router.py tests/test_server.py -q
python -m coverage report -m
```

This path completed the relevant suite and produced valid coverage;
dependency pinning remains a separate environment-maintenance task.

## Scope

In scope:

- OAuth state, callback, token exchange, refresh, logout, and redaction.
- Responses request/event mapping.
- Provider routing, readiness, catalog, and profile isolation.
- Server OAuth and Chat Completions routes.
- TurnEngine tool loop and approval preservation.
- GUI provider sign-in/status/sign-out behavior.
- Manual live smoke testing with an opt-in test account.

Out of scope:

- Upgrading Vite/Vitest versions.
- Replacing the `xlsx` parser.
- Adding real OAuth credentials to CI.
- Introducing a second aisuite or ACP agent loop.

## Workstreams

### P0: Repair Full Test Collection

**Goal:** Make server coverage and regression results trustworthy.

Tasks:

1. Recreate the repository-compatible Python environment.
2. Resolve the `pydantic.root_model` import failure through the project’s
   declared dependency set, without an unrelated application change.
3. Run the Codex provider, router, and server tests together.
4. Collect line and branch coverage for `coworker.server.app` and
   `coworker.server.manager`.
5. Store high-volume logs under `temp/`, not in the repository.

Exit criteria:

- No collection errors.
- Existing tests pass.
- Coverage output identifies executed server route lines.

### P0: Add Focused OAuth Route Coverage

**Goal:** Cover the public OAuth lifecycle at the HTTP boundary.

Tests to add or confirm in `tests/test_server.py`:

- Login rejects disallowed origins.
- Login returns an authorization URL and opens the browser through a mock.
- Login rate limiting is separate from Chat Completions rate limiting.
- Callback rejects missing code/state.
- Callback rejects OAuth provider errors.
- Callback rejects unknown, reused, and expired state.
- Status returns no secret fields.
- Logout clears the Codex profile and invalidates refresh state.
- Codex logout does not affect the ordinary OpenAI profile.

Exit criteria:

- Every OAuth route has success and failure assertions.
- No test assertion requires a real token.
- Response and captured log text contain no secret values.

### P0: Add Harness-Preservation Integration Tests

**Goal:** Prove the provider does not take ownership of OpenWorker tools.

Tests to add or strengthen:

- Multiple model/tool rounds through `TurnEngine`.
- Approval is required before a write-capable tool.
- Rejection prevents tool execution.
- Tool result is included in the next provider request.
- Completed tool calls are not repeated after retry.
- Disconnect/cancel does not leave a background request.

Exit criteria:

- The test uses a fake Codex transport but the real `TurnEngine`.
- Approval and tool execution are asserted at the OpenWorker boundary.

### P1: Improve Provider Mapping Coverage

**Goal:** Cover the remaining 20% of `codex_auth.py` and 14% of
`codex_provider.py`.

Add focused tests for:

- All callback error and token exchange failure branches.
- Refresh HTTP errors, invalid payloads, and concurrent callers.
- Logout race with an in-flight refresh or login.
- Every supported Responses SSE event alias.
- Malformed JSON argument fragments.
- Missing event fields and upstream error events.
- Incomplete/cancelled responses.
- Timeout and generator cancellation cleanup.
- Image/file mapping if retained in the supported contract.
- Provider metadata in `AssistantTurn.extras`.

Exit criteria:

- `codex_auth.py` reaches at least 90% line coverage.
- `codex_provider.py` reaches at least 90% line coverage.
- Branch coverage is collected for refresh, retry, and stream error paths.

### P1: Isolate Registry And Catalog Coverage

**Goal:** Avoid a misleading low percentage caused by unrelated providers.

Add tests focused on:

- Codex descriptor fields and experimental/provisional metadata.
- Prefix parsing for `openai-codex:<model>`.
- Codex-only provider construction.
- Normal `openai:<model>` provider construction.
- Configured/readiness states before and after OAuth login.
- Unknown model diagnostics.
- Conservative fallback catalog behavior.

Exit criteria:

- Codex-specific registry paths are directly covered.
- Catalog tests do not claim that every API-key model is OAuth-entitled.

### P1: Add GUI Contract Tests

**Goal:** Validate the OAuth UI without requiring a browser login in CI.

Add or strengthen Vitest/Playwright tests for:

- OAuth provider card has no API-key input.
- Sign-in action calls the OAuth login endpoint.
- Signed-in account is rendered.
- Expired and refresh-failed states show recovery actions.
- Sign-out calls the correct endpoint.
- Ordinary OpenAI provider remains API-key based.
- OAuth provider can be selected only when readiness rules allow it.

Exit criteria:

- GUI tests use mocked API responses.
- No test opens a real authorization URL.
- Existing build and Playwright suites remain green.

### P2: Add Contract Fixtures And Fuzzing

**Goal:** Make upstream event changes fail diagnostically.

Tasks:

- Keep sanitized JSON fixtures for response, stream, reasoning, tool calls,
  errors, and incomplete responses.
- Add property-based tests for fragmented tool-call JSON assembly.
- Add malformed event fixtures with missing type, id, index, and arguments.
- Assert stable, secret-free diagnostic errors.

Exit criteria:

- Fixtures contain no real account identifiers or tokens.
- Parser failures identify the event category without dumping upstream payloads.

### P2: Manual Live Smoke Test

**Goal:** Validate assumptions that mocks cannot prove.

Use `docs/codex-oauth-live-test.md` with an opt-in test account and a
disposable project directory.

Required checks:

- Login/callback.
- Text response.
- Streaming response and `[DONE]`.
- Read-only tool loop.
- Approval-controlled write tool.
- Second model turn after tool output.
- Logout and provider isolation.
- Refresh/expiry, or an explicit statement that it was not observed.

Live testing must remain manual and excluded from ordinary CI.

## Validation Matrix

| Area | Automated | Live |
|---|---|---|
| PKCE state and callback errors | Required | Optional confirmation |
| Token exchange and refresh logic | Mocked | Required for release confidence |
| Secret redaction | Required | Required spot check |
| Responses mapping | Required fixtures | Required text/stream confirmation |
| Tool loop | Real `TurnEngine` + fake provider | Required |
| Approval behavior | Required | Required |
| Model entitlement | Not reliable | Required |
| GUI OAuth states | Required mocks | Required sign-in walkthrough |
| Logout/isolation | Required | Required |

## Suggested PR Order

1. Repair the dependency environment and make server tests collectible.
2. Add server OAuth lifecycle and route coverage.
3. Add TurnEngine tool-loop preservation coverage.
4. Add provider parser/error branch coverage.
5. Add Codex-specific registry/catalog coverage.
6. Add GUI OAuth contract coverage.
7. Run the manual live test and attach only redacted results.

## Completion Definition

This plan is complete when:

- The full relevant automated suite runs without collection errors.
- OAuth/auth and server routes have success, failure, and redaction coverage.
- Codex provider and auth modules meet the agreed coverage threshold.
- Tool loop and approval ownership are verified through the real `TurnEngine`.
- GUI OAuth states are covered with mocked API tests.
- A manual live test has either passed all required checks or clearly recorded
  which upstream-dependent checks remain unverified.
