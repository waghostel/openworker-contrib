# Codex OAuth OpenAB Alignment Plan

## Execution Status

Implemented or covered by local regression tests:

- OAuth authorize/callback configuration and local regression coverage.
- Isolated credential handling and redacted status exposure where covered by tests.
- GUI wording and `pollCodexLogin` helper coverage.
- GUI `ProviderSetup` `handleCodexLogin` hook integration coverage.
- Mocked provider, refresh/401, logout, and request-contract regression coverage.
- Cross-process refresh transactions and rotating-token subprocess coverage.
- Credential revision/identity binding for transport readiness callbacks.
- Completed-only streaming readiness and categorized/redacted upstream errors.
- Explicit opt-in subscription transport wiring and request-contract fixtures.
- Server and GUI separation of OAuth sign-in from selected-model readiness.
- Safe headless/manual callback completion from a loopback callback URL or code/state;
  token-shaped fields are rejected and never returned in errors.

Not yet demonstrated in source or live validation:

- The private ChatGPT subscription contract against the real service.
- Account entitlement/model catalog discovery and canonical subscription routing.
- Real upstream refresh-token rotation behavior; local cross-process locking is covered by subprocess tests.
- Real OAuth `ProviderSetup` callback lifecycle; local browser and manual/headless
  callback paths are covered by regression tests.

Still requires opt-in/live validation before production confidence:

- Real callback with the bundled OAuth client and the configured loopback port.
- Real no-API-key text and streaming inference through the private ChatGPT backend.
- Account entitlement/model catalog discovery.
- Real upstream refresh-token rotation behavior.
- Live server-side transport readiness and richer entitlement status.

The implementation must continue to report the subscription transport as unverified
until the live no-API-key inference checks pass.

### CodeGraph-derived progress/status

Completed:

- Logout-readiness regression coverage.
- Mocked refresh/401 tests.
- Automated cross-process refresh-lock coverage.
- GUI `pollCodexLogin` helper tests.
- GUI `ProviderSetup` `handleCodexLogin` hook integration coverage.
- Transport readiness is recorded only after a successful provider turn; OAuth
  sign-in alone remains model-unverified.
- Readiness now also requires a non-expired current access token and the selected
  model to be present in the verified model set.
- SecretStore transactions use a separate OS-level lock file on Windows and POSIX;
  refresh read -> HTTP -> rotated-credential commit is held in one transaction.
- Responses upstream failures expose non-secret categories: invalid token,
  entitlement, quota, unsupported feature, incomplete, or upstream.
- Subscription request fixtures cover private fields while public mode excludes them.
- GUI and server status expose signed-in, transport-unverified, and model-ready states separately.
- Status now explicitly reports `model_ready`, `transport_status`, and observed
  verified models even when readiness is false, allowing the GUI to distinguish
  no verified subscription model from a successful transport.
- Last upstream failures now persist only validated non-secret categories and UTC
  timestamps; provider, registry, server status, and GUI type coverage include
  focused propagation/redaction tests.
- The opt-in live smoke harness accepts explicit subscription transport, endpoint,
  originator, account-id, and entitled-model settings without touching CI.
- The local callback API supports remote-browser/headless completion without asking the
  user to paste access or refresh tokens.
- Live-smoke evidence redaction now also scrubs bearer strings and OAuth callback query
  values, with side-effect-free unit coverage.
- The opt-in live smoke can copy an explicitly selected Codex OAuth profile into its
  temporary state directory without requiring the operator to paste an access token.
- A redacted live-evidence template defines the required manual checks and
  prevents fixture/dry-run results from being recorded as production evidence.
- Official OpenAI Codex source partially confirms ChatGPT backend auth requirements:
  account identity, JSON content type, and `OAI-Product-Sku: codex`; its JWT
  parser also defines `chatgpt_account_id`, `chatgpt_plan_type`, and
  `chatgpt_user_id` claims.

Incomplete:

- The real OAuth callback remains live-unverified; local browser and manual/headless
  callback paths are verified by server and GUI regression tests.
- No-key text/streaming inference.
- The private inference POST path/body and entitlement catalog remain upstream-unverified.
- Full account entitlement/model discovery; successful models are currently
  recorded as observed transport evidence only.
- The real tool loop/approval path.
- Real refresh/rotation validation.

The `ProviderSetup` hook lifecycle and local manual callback path now have mocked
integration coverage, while the real OAuth callback remains unverified.
`status.model_ready` means a valid
token plus a successfully completed transport request, not confirmed account
entitlement; observed successful models are exposed separately. The dry-run
tool loop uses a scripted provider, not the real `CodexProvider`. Do not claim
production readiness until real no-key inference succeeds.

### Validation status

The latest targeted Codex provider/server suites pass 260 tests, the CI-equivalent
backend command including supporting suites passes 332 tests, and the Codex
registry/router integration adds 1 passing test, the live-smoke redaction suite
passes 2 tests, and the GUI suite passes 93 tests,
with one existing `httpx` deprecation warning. The repository includes a non-live
CI workflow with separate backend, GUI, and Windows SecretStore-lock jobs and explicit timeouts. The full
backend suite is still a separate broader regression check and must not be
confused with live OAuth or subscription validation. The latest full local run
was not clean (`1296 passed, 22 failed, 1 skipped`); failures were in unrelated
Slack relay/optional messaging paths, live OpenCode smoke tests with invalid
credentials, and other environment-sensitive regressions. They are not counted
as Codex alignment evidence.

Real OAuth live validation is incomplete. The dry-run result was 19/19 passed
with a scripted provider only; it is not evidence of a real OAuth callback,
entitlement, no-key inference, or production readiness. The opt-in PowerShell
command is:

```powershell
$env:COWORKER_LIVE_SMOKE = "1"
# Prefer this explicit source-state path after completing OAuth in the server/GUI.
$env:CODEX_LIVE_SOURCE_STATE_DIR = "<authorized-state-directory>"
rtk proxy .venv\Scripts\python scripts/live_codex_smoke.py
```

Run this only with an explicitly authorized test account. Redact access and
refresh tokens, authorization codes, PKCE verifiers, bearer headers, callback
URLs, account identifiers, and raw provider responses from terminal output,
logs, screenshots, and reports. See `docs/codex-oauth-live-test.md` for the
live-test procedure.

Local regression, cross-process safety, subscription request fixtures, callback
redaction, selected-model readiness, registry/router callback wiring, and the
targeted backend/GUI suites are achieved. A dated NOT RUN live evidence ledger
is recorded in `docs/codex-oauth-live-evidence-2026-08-04.md`; it does not
replace authorized upstream evidence. The overall plan remains at
**OAuth login implemented, subscription model transport unverified** until real
no-key inference succeeds.

## Objective

Repair OpenWorker's ChatGPT/Codex OAuth integration so a successful OAuth sign-in
results in a usable subscription-backed model session, while preserving the
existing OpenWorker boundaries:

- `ProviderClient` remains the engine-facing provider interface.
- `TurnEngine` remains the owner of tool calls, permissions, approvals, retries,
  session history, and tool execution.
- OpenWorker does not need to invoke the Codex CLI for every request.
- API-key OpenAI and other providers remain isolated and unchanged.

OpenAB's native agent is prior art, not a drop-in dependency. Its documented
flow uses native OAuth plus a ChatGPT subscription backend and a provider/model
route, while OpenWorker should adapt those ideas to its own `ProviderClient`
and `TurnEngine` architecture.

## Problem Statement

The current implementation proves only:

```text
Browser sign-in -> OAuth callback -> token exchange -> local token storage
```

It does not yet prove:

```text
Stored OAuth credential -> ChatGPT subscription transport -> usable model turn
```

Current assumptions are provisional and may be wrong:

- Authorize URL: `https://auth.openai.com/authorize`
- Client ID: `coderd`
- Scope: `openid profile email offline_access model.request`
- API endpoint: `https://api.openai.com/v1/responses`
- Model IDs: `chatgpt-4o`, `chatgpt-4o-mini`, `o3`, `o4-mini`

OpenAB documents a materially different native-agent contract:

- Canonical provider route: `openai/<model>`
- Native OAuth command: `openab-agent auth codex-oauth`
- Loopback callback around `localhost:1455`
- Headless paste flow and device flow support
- Credential fields including `access`, `refresh`, `expires`, and account identity
- Default OpenAI subscription base URL: `https://chatgpt.com/backend-api`
- Subscription models such as `gpt-5.3-codex`, `gpt-5.4-mini`, and `gpt-5.5`

These values must be validated against the OpenAB implementation and a real,
opt-in account before becoming production defaults.

## Design Principles

### Keep auth and inference separate

OAuth acquisition/refresh/storage and model request transport are separate
axes. A correct PKCE flow does not imply that a token can be sent to every
OpenAI-compatible endpoint.

### Keep OpenWorker's harness boundary

The repaired provider must return `AssistantTurn`, `ToolCall`, and
`StreamChunk`. It must not move tool execution, approval, permission, or session
lifecycle into Codex CLI, OpenAB, or a second agent loop.

### Make provider/model selection explicit

The selected model must unambiguously select the subscription-backed transport.
Signing in alone must not silently leave the current session on another
provider.

### Fail closed on uncertain upstream contracts

Unknown endpoint, model, token audience, or account entitlement must produce a
diagnostic error. Do not silently fall back to an API key or another provider.

### Never log credentials

Access tokens, refresh tokens, authorization codes, PKCE verifiers, complete
authorization URLs, and bearer headers must not appear in logs, tests, reports,
or screenshots.

## Current Code Boundaries

Primary files:

- `coworker/providers/codex_config.py`: OAuth and endpoint defaults
- `coworker/providers/codex_auth.py`: PKCE, callback, token storage, refresh
- `coworker/providers/codex_provider.py`: Responses-style transport and parsing
- `coworker/providers/registry.py`: descriptor and provider construction
- `coworker/providers/matrix.py`: model catalog fallback
- `coworker/providers/router.py`: model prefix routing
- `coworker/server/app.py`: login, callback, status, logout, Chat Completions
- `coworker/server/manager.py`: readiness, configured state, model selection
- `surfaces/gui/src/providers/ProviderSetup.tsx`: OAuth UI
- `surfaces/gui/src/api.ts`: OAuth API client functions
- `tests/test_codex_provider.py`: provider/auth/TurnEngine fixtures
- `tests/test_server.py`: HTTP and WebSocket integration tests
- `surfaces/gui/src/providers/ProviderSetup.test.tsx`: GUI OAuth contract tests

## Phase 0: Confirm The Upstream Contract

Before changing defaults, compare OpenAB source and current OpenAI behavior.

Tasks:

1. Inspect OpenAB's native agent OAuth descriptor and identify the exact:
   - authorize URL
   - token URL
   - client ID
   - redirect URI
   - scopes
   - token request encoding
   - token response fields
   - refresh behavior
2. Identify the exact OpenAB inference request:
   - base URL
   - path
   - required headers
   - request body shape
   - streaming format
   - model naming
   - account/workspace identity headers, if any
3. Confirm whether the ChatGPT backend uses the OpenAI Responses schema,
   Chat Completions schema, or a private variant.
4. Confirm whether `chatgpt.com/backend-api` is required for subscription
   auth and whether `api.openai.com/v1/responses` is API-key-only for the
   relevant account.
5. Record all findings in `docs/codex-oauth-contract.md` with source dates and
   confidence levels.

Exit criteria:

- No new endpoint/client/scope default is added based only on inference.
- The contract identifies the exact transport needed for a real subscription
  request, or explicitly records that the upstream contract remains unknown.

## Phase 1: Correct OAuth Login And Callback

Tasks:

1. Correct the authorization endpoint and query parameters based on Phase 0.
2. Ensure the redirect URI is exactly the URI accepted by the client:
   - host (`localhost` vs `127.0.0.1`)
   - port
   - path
   - URL encoding
3. Preserve PKCE verifier/state in the same backend process that receives the
   callback.
4. Support browser callback and a safe headless/manual paste flow.
5. Add device flow only if the upstream provider exposes a supported device
   authorization endpoint.
6. Make the callback page distinguish:
   - OAuth provider error
   - missing code/state
   - state mismatch
   - token exchange failure
   - successful OpenWorker sign-in
7. Poll status only after callback completion; do not treat opening the browser
   as successful authentication.

Required status distinction:

```text
login_started != callback_received != token_exchange_succeeded != model_ready
```

Exit criteria:

- A real callback request reaches `/codex/callback`.
- Status becomes `signed_in` only after a valid token is persisted.
- Browser login ending on a ChatGPT web page without callback is reported as an
  incomplete login, not as success.

## Phase 2: Credential Profile And Refresh

Tasks:

1. Keep Codex subscription credentials isolated from `provider:openai` API keys.
2. Add an account identity field such as `account_id` if the upstream token or
   response supplies one.
3. Store only the fields required by the validated contract:
   - access token
   - refresh token
   - expiry
   - account identity
   - provider/auth version metadata if migration requires it
4. Preserve single-flight refresh and generation invalidation.
5. If multiple OpenWorker processes can share the credential store, replace
   in-process-only coordination with a cross-process safe storage strategy.
6. Ensure refresh token rotation cannot submit the same old refresh token from
   multiple processes.
7. Never fall back from a failed OAuth profile to `OPENAI_API_KEY` silently.

Exit criteria:

- Concurrent refresh tests prove one refresh request per profile/expiry window.
- Logout invalidates in-flight refresh/login commits.
- Status exposes account/expiry health but no credential material.

## Phase 3: Subscription Inference Transport

Create a transport adapter based on the validated OpenAB/upstream contract.

Tasks:

1. Decide whether to evolve `CodexProvider` or add a dedicated
   `ChatGPTSubscriptionProvider` behind the same `ProviderClient` interface.
2. Use the validated ChatGPT backend base URL and path.
3. Add required subscription identity headers or request fields, if validated.
4. Implement non-streaming text responses.
5. Implement streaming events and map them to `StreamChunk`.
6. Implement reasoning only according to the public/private contract that is
   safe to expose.
7. Implement function-call mapping:
   - stable call IDs
   - fragmented JSON arguments
   - tool result continuation
   - malformed argument diagnostics
8. Handle upstream errors separately:
   - invalid OAuth token
   - expired token
   - model not entitled
   - subscription quota/usage limit
   - unsupported request feature
9. Preserve timeout, cancellation, disconnect, and retry cleanup.
10. Do not use a generic OpenAI API key client for OAuth requests unless the
    validated contract explicitly permits it.

Exit criteria:

- A sanitized fixture reproduces the real subscription response/event shape.
- The provider can complete text and streaming turns with no API key.
- A 401 triggers one refresh/retry, while a second 401 fails clearly.

## Phase 4: Model Catalog And Routing

Tasks:

1. Decide whether to keep `openai-codex:<model>` as a compatibility alias or
   migrate to canonical `openai:<model>` routing.
2. Prefer the canonical route used by OpenAB if it does not conflict with the
   existing API-key provider behavior.
3. Add an explicit auth/runtime distinction if the same model prefix supports
   both API-key and subscription auth.
4. Obtain the live account model catalog when supported.
5. Keep a conservative fallback catalog only for offline display.
6. Do not list models that are not validated for the current entitlement.
7. Require explicit model selection after OAuth login when the existing default
   belongs to another provider.
8. Show the effective provider, model, and auth mode in GUI/server status.

Example desired state:

```text
provider: openai
model: gpt-5.5
auth: ChatGPT/Codex subscription
runtime: OpenWorker TurnEngine + subscription transport
```

Exit criteria:

- Selecting a subscription model cannot route to the API-key provider.
- Signing in does not falsely imply that the current session changed models.
- Unknown/entitlement-blocked models fail with actionable diagnostics.

## Phase 5: GUI And Server UX

Tasks:

1. Change the UI wording from generic `Signed in` to a state that distinguishes
   OAuth login from model readiness.
2. Display:
   - callback pending
   - signed in
   - model catalog loading
   - no entitled model
   - transport unavailable
   - refresh failed
3. After successful login, offer an explicit `Use subscription model` action
   or model picker step.
4. Show the selected model/auth mode in the provider card and composer.
5. Add a retry action when the browser remains on ChatGPT without callback.
6. Keep OpenAI API-key setup and Codex subscription setup visually and
   credential-wise separate.
7. Add a server diagnostic endpoint or safe status fields for:
   - OAuth state
   - selected model
   - provider route
   - transport readiness
   - last non-secret upstream error category

Exit criteria:

- A user can tell whether they are merely signed in or actually ready to use
  a ChatGPT subscription model.
- The UI never asks the user to paste an access token.

## Phase 6: TurnEngine Compatibility

Keep the OpenWorker execution model unchanged.

Tests must prove:

- text response through the subscription provider
- streaming response through the subscription provider
- model tool call through the real `TurnEngine`
- approval required before a write-capable tool
- rejection prevents execution
- tool result creates the second model turn
- cancellation closes provider/network resources
- retry does not repeat completed tools
- API-key OpenAI and other providers remain unaffected

The native OpenAB agent or Codex CLI must not create a second tool loop inside
OpenWorker.

## Phase 7: Test Matrix

### Automated tests

- PKCE state and callback validation
- exact redirect URI construction
- authorize URL contract
- token exchange request body and response mapping
- account identity extraction
- refresh and refresh-token rotation
- concurrent refresh across one and multiple processes
- logout/login race
- ChatGPT backend request mapping
- non-stream and stream parsing
- 401 refresh/retry
- model entitlement and unknown-model errors
- provider/profile isolation
- model routing/default selection
- server status/readiness
- GUI login/readiness/error states
- TurnEngine tool loop/approval/cancellation

### Manual live test

Use `docs/codex-oauth-live-test.md`, expanded for the validated backend
contract. Required evidence:

1. Browser login reaches the OpenWorker callback.
2. Status changes only after token exchange.
3. A subscription model is explicitly selected.
4. Text response succeeds without an API key.
5. Streaming succeeds.
6. A read-only tool completes through OpenWorker.
7. An approval-controlled tool is blocked until approved.
8. Logout and profile isolation succeed.
9. Refresh/expiry is observed or explicitly marked unverified.

Manual live testing remains opt-in and must not run in ordinary CI.

## Migration And Compatibility

If routing changes from `openai-codex:<model>` to `openai:<model>`:

1. Preserve a temporary explicit migration for persisted model preferences.
2. Do not merge API-key and subscription credentials in one profile.
3. Show the migrated auth mode in status.
4. Add tests for old preferences and new canonical preferences.
5. Remove the alias only after persisted state and documentation no longer rely
   on it.

Do not add compatibility layers without a concrete persisted-state or external
consumer requirement.

## Risks And Decision Gates

1. **Private backend risk:** `chatgpt.com/backend-api` may be undocumented or
   change without notice. The project must explicitly accept or reject this
   maintenance risk.
2. **Terms/account risk:** subscription OAuth use from a third-party tool must
   remain compliant with applicable provider terms and account policy.
3. **Token security:** ChatGPT subscription tokens have account-level impact;
   local storage and logs require strict redaction.
4. **Model entitlement:** account plan and workspace determine model access;
   static catalog entries cannot prove entitlement.
5. **Multi-process storage:** file-based SecretStore needs cross-process locking
   before refresh-token rotation can be considered production-safe.
6. **Transport mismatch:** never conclude that OAuth works from browser login
   alone; require a successful no-API-key inference request.

## Completion Definition

The repair is complete only when all conditions hold:

- Browser or supported headless OAuth callback reaches OpenWorker.
- Valid subscription credentials are stored in an isolated profile.
- The selected subscription model uses the validated ChatGPT/Codex transport.
- A real text request succeeds without `OPENAI_API_KEY`.
- Streaming succeeds without `OPENAI_API_KEY`.
- OpenWorker's real `TurnEngine` owns tools and approvals for a second turn.
- API-key OpenAI and other providers pass regression tests.
- GUI distinguishes signed-in from model-ready.
- Refresh, logout, redaction, and profile isolation are tested.
- Manual live evidence is recorded separately from ordinary CI.

Until the real no-API-key inference request succeeds, the implementation must
be described as **OAuth login implemented, subscription model transport
unverified**.

## Suggested Implementation Order

1. Phase 0 contract verification against OpenAB source and a redacted live
   request failure.
2. Phase 1 authorize/callback correction.
3. Phase 3 ChatGPT subscription transport.
4. Phase 4 model/catalog/routing correction.
5. Phase 5 GUI readiness states.
6. Phase 2 cross-process credential safety.
7. Phase 6 TurnEngine regression matrix.
8. Phase 7 manual live test and release decision.
