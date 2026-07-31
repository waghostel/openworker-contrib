# Codex OAuth Refresh Epoch Race Fix Plan

Status: implemented
Target branch: `feat/codex-oauth-provider`

## Objective

Prevent an in-flight OAuth token refresh from restoring credentials after logout or overwriting credentials from a newer login. Replace boolean refresh invalidation with a per-profile generation (epoch) that is checked before any refresh result is persisted, and make lifecycle transitions atomic with the refresh state.

## Problem statement

The refresh leader performs HTTP work outside the condition lock, then commits only while holding the profile refresh state condition. Logout, forced refresh, and login all advance the generation and scrub cached state without orphaning the stable state object. This prevents an older refresh from recreating a deleted profile or overwriting tokens stored by a newer login.

The fix must enforce this invariant:

> A refresh operation may persist its response only when the profile generation captured before the HTTP request still matches the current generation immediately before storage.

The login ordering invariant is:

> After pending-state and redirect validation, each login reserves the next monotonically increasing per-profile login operation ID and advances the refresh generation before its token exchange. A successful exchange may commit only if its ID is still the latest active login and its reserved generation is unchanged; the commit then advances the generation and stores tokens while holding the profile condition.

Logout clears the active login operation and advances the generation, so an
in-flight callback cannot recreate credentials. A later login supersedes every
earlier callback, while a failed or malformed callback changes no credentials
and cannot clear or invalidate a newer operation.

## Work items

### 1. Replace boolean invalidation with a generation counter

- Update `_RefreshState` in `coworker/providers/codex_auth.py` to track an integer generation instead of `invalidated`.
- Increment the generation whenever stored credentials are explicitly invalidated or replaced by an authentication lifecycle action.
- Keep the same `_RefreshState` object while an operation is in flight; do not remove it in a way that leaves an untracked leader holding an orphaned state.
- Preserve the existing single-flight fields and behavior for `refreshing`, `completed`, `result`, `timestamp`, and the condition variable.
- State objects are retained for process lifetime to preserve single-flight identity; they are never deleted by TTL cleanup.
- Document the lock-order rule if both `_refresh_states_lock` and `state.cond` are required, and use that order consistently to avoid deadlocks.

### 2. Make refresh persistence generation-safe

- In `_refresh()`, capture the current generation while holding `state.cond` when the caller becomes leader.
- Perform the HTTP request without holding the condition lock, preserving waiter behavior.
- Reacquire `state.cond` before persisting a successful response.
- Compare the captured generation with the current generation before calling `_store_tokens()`.
- If the generation changed, discard the response without writing tokens, clearing newer credentials, or setting `refresh_failed` on a newer session.
- Only publish `state.result` and `state.completed=True` when the refresh belongs to the current generation.
- Wake all waiters in every terminal path, including timeout, request failure, malformed response, generation mismatch, and successful refresh.
- Ensure a waiter observing a discarded generation can retry as leader only when a refresh token still exists for the current profile.

### 3. Commit and invalidate lifecycle transitions atomically

- Make `complete_login()` increment the generation, clear `completed`/`result`/`timestamp`, and call `_store_tokens()` under the same `state.cond` critical section. Keep the authorization-code HTTP exchange outside the lock.
- Change `logout()` to increment the profile generation, clear cached result fields, and delete the profile under `state.cond`.
- Mark the profile unusable before deletion; if SecretStore deletion fails, return `{ok: false}` and keep an in-memory revocation marker so persisted credentials cannot be returned.
- Do not remove an in-flight state from `_refresh_states`, and do not set `refreshing=False` from logout or clear-token transitions.
- Ensure logout returns only after the generation has been advanced and credentials have been deleted, or explicitly reports the deletion failure.
- Make `clear_token()` atomically increment the generation, scrub cached result fields, set expiry to `0.0`, and persist the profile under `state.cond`.
- If the expiry write fails, raise a controlled persistence error and retain the in-memory fail-closed marker; a later refresh or login must clear it before publishing a token.
- Preserve the intended 401 retry behavior: clearing expiry forces a new refresh cycle without allowing an older in-flight cycle to persist its response.
- Successful `complete_login()` advances the generation before storing newly exchanged credentials, protecting rapid logout/re-login without splitting the commit across locks.

### 4. Prevent stale refresh side effects

- Ensure `_set_refresh_failed()` is generation-aware or is called only after confirming the operation still belongs to the current generation.
- A stale refresh failure must not mark a newly logged-in account as `refresh_failed`.
- A stale refresh success must not recreate a logged-out profile.
- A stale refresh success must not overwrite access, refresh, account, or expiry fields from a newer login.
- Retain completed-state TTL cleanup without deleting active refresh states: when a completed result is older than `_REFRESH_STATE_TTL`, clear `result`, set `completed=False`, and reset `timestamp`.
- Scrub stale cached token fields whenever the stable state is accessed; logout and clear-token scrub immediately.

### 5. Add deterministic concurrency tests

- Add barrier/event-based tests in `tests/test_codex_provider.py`; do not use timing-only sleeps as the primary synchronization mechanism. Every worker is joined and checked with `assert not thread.is_alive()`.
- Reset module-level `_refresh_states` between tests without deleting state objects during production operation.
- Test the old refresh versus the atomic `complete_login()` commit, in addition to logout, re-login, clear-token, and single-flight overlap.
- Test logout during an in-flight successful refresh:
  - pause the mocked token endpoint after the leader starts;
  - call `logout()`;
  - release the refresh response;
  - assert the profile remains deleted and the refresh result is not returned or cached.
- Test logout followed by immediate login as a different account while the old refresh is in flight:
  - store account A and start its refresh;
  - logout and store account B credentials;
  - release account A's refresh;
  - assert all account B fields remain unchanged.
- Test `clear_token()` during an in-flight refresh:
  - assert the old generation is discarded;
  - assert at most one subsequent refresh cycle becomes leader;
  - assert waiters receive only the current generation's result.
- Test stale refresh failure after re-login:
  - assert it does not set `refresh_failed` on the new profile.
- Retain or add a baseline single-flight test proving concurrent callers produce one HTTP refresh request for the same generation.
- Test last-initiated-login-wins with two events: login A reserves and pauses
  its exchange, login B reserves and commits first, then A completes; assert B
  remains stored and A returns the controlled `sign-in superseded` failure.
- Test logout while a login exchange is paused; assert the worker terminates,
  returns the same controlled superseded failure, and no profile is recreated.
- Test both provider methods fail before a request when logout deletion fails,
  and retry no more than once after `clear_token()` cannot persist its expiry
  invalidation.

### 6. Add remaining security regression coverage

- Add a test that `_validate_endpoint()` rejects an unknown HTTPS host by default.
- Add a test that a custom host is accepted only when explicitly configured through `CODEX_API_BASE`.
- Add a server test proving repeated Codex login requests receive HTTP 429 with `Retry-After` without consuming the Chat Completions rate-limit bucket.
- Add a deterministic test for completed-result TTL scrubbing by patching `_now()`; assert that the `_RefreshState` identity remains in `_refresh_states`.

### 7. Validate and review

- Run the focused auth and concurrency tests first.
- Run the full Codex/provider/engine suite.
- Run the Chat Completions and login server tests.
- Inspect the final diff for unrelated changes, token leakage, lock-order inconsistencies, and state shared across tests.
- Final concurrency-focused review completed; the required validation commands pass.

## Validation commands

```powershell
python -m pytest tests/test_codex_provider.py -k "refresh or logout or clear_token or complete_login or endpoint or single_flight or ttl" -x -v
python -m pytest tests/test_server.py -k "codex and (login or rate)" -x -q
python -m pytest tests/test_codex_provider.py tests/test_providers.py tests/test_catalog.py tests/test_connector_registry.py tests/test_engine.py tests/test_cloud_server.py tests/test_provider_router.py -x -q
python -m pytest tests/test_server.py -k "test_chat_completions or codex" -x -q
```

## Acceptance criteria

- Logout cannot be followed by credentials reappearing when an older refresh completes.
- An older account's refresh cannot overwrite credentials from a newer login.
- A stale refresh failure cannot mark a newer session as failed.
- `clear_token()` safely invalidates the current generation without creating concurrent refresh leaders.
- Failed logout and clear-token writes cannot expose a stale persisted token; callers receive an explicit failure and all in-flight waiters terminate.
- Concurrent callers in one generation still produce exactly one refresh HTTP request.
- All waiters terminate and observe either the current generation's token or `None`; none receive a stale token.
- Login, logout, and clear-token transitions cannot expose a partially committed generation or retain a stale cached access token.
- Login commits are deterministic: only the latest initiated login can publish
  credentials, and superseded callbacks never expose token values or persist
  their response.
- Every event/barrier worker terminates; concurrency tests assert no worker is
  left alive and error/log assertions contain no token values.
- Completed cached results are scrubbed after TTL while their `_RefreshState` identity remains stable.
- Endpoint allowlist and login-specific rate-limit behavior have automated regression coverage.
- Existing provider, engine, server, and GUI-facing API behavior remains green.

## Expected change boundary

- `coworker/providers/codex_auth.py`
- `tests/test_codex_provider.py`
- `tests/test_server.py` only for login-specific rate-limit coverage
- This plan file

## Out of scope

- Live OAuth smoke testing with real OpenAI credentials
- GUI end-to-end automation
- Changes to the Responses API wire contract or model catalog
- Refactoring unrelated SecretStore or provider-manager behavior
