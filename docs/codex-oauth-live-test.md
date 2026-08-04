# Codex OAuth Live Test Runbook

This runbook verifies the real ChatGPT/Codex OAuth flow without placing real
credentials in CI, fixtures, logs, or pull requests.

For a first-time operator walkthrough with expected results and PowerShell
cleanup commands, see `docs/codex-oauth-manual-test-step-by-step.md`.

## Preconditions

- Use a dedicated test account with the required ChatGPT/Codex entitlement.
- Run the server on loopback only. Do not expose it with `--host 0.0.0.0`.
- Use a disposable project directory under `temp/`.
- Confirm the OAuth contract is still provisional. The client ID, scopes,
  endpoints, and model IDs may change without notice.
- Do not paste authorization URLs, access tokens, refresh tokens, or bearer
  headers into tickets, chat, CI artifacts, or screenshots.

For subscription validation, set the transport explicitly and supply the
operator-approved private contract values. Do not infer these values from the
public Responses endpoint:

```powershell
$env:COWORKER_LIVE_SMOKE = "1"
$env:CODEX_TRANSPORT = "subscription"
$env:CODEX_SUBSCRIPTION_ENDPOINT = "https://chatgpt.com/backend-api/codex/responses"
$env:CODEX_SUBSCRIPTION_ORIGINATOR = "openworker"
$env:CODEX_ACCOUNT_ID = "<explicit-account-id-if-required>"
$env:CODEX_SMOKE_MODEL = "<entitled-subscription-model>"
# Alternative to CODEX_ACCESS_TOKEN: copy the already-authorized Codex profile
# from this explicitly selected state directory into the temporary smoke store.
$env:CODEX_LIVE_SOURCE_STATE_DIR = "<explicit-state-directory>"
.\.venv\Scripts\python scripts\live_codex_smoke.py
```

`CODEX_LIVE_SOURCE_STATE_DIR` is opt-in and must point to the state directory used
by the completed OAuth login. The smoke copies only the Codex profile, never writes
to the source directory, and deletes its temporary credential store on exit. Do not
set both this variable and `CODEX_ACCESS_TOKEN` unless intentionally testing the
explicit environment-token path.

The private endpoint and request fields remain provisional and are not validated
by dry-run or fixture tests. Use only an authorized disposable test account.
Record redacted results using `docs/codex-oauth-live-evidence-template.md`; do
not attach raw terminal output or the temporary credential state directory.

## Start The Server

From the repository root:

```powershell
Test-Path -LiteralPath "temp"
New-Item -ItemType Directory -Force -Path "temp\codex-live-project"

$env:COWORKER_PORT = "8765"
$env:CODEX_EXPERIMENTAL = "1"

.\.venv\Scripts\openworker-server.exe `
  --cwd "$pwd\temp\codex-live-project" `
  --port 8765
```

Use the repository-compatible virtual environment. If server import fails with
`KeyError: 'pydantic.root_model'`, repair the environment before continuing.

## Sign In

Use the GUI provider settings and select `ChatGPT / Codex (OAuth)`, then click
`Sign in with OpenAI`. Complete browser login and MFA if required. The expected
loopback callback is:

```text
http://127.0.0.1:8765/codex/callback
```

The API alternative starts the same browser flow:

```powershell
Invoke-RestMethod `
  -Method Post `
  -Uri "http://127.0.0.1:8765/v1/providers/openai-codex/login" `
  -Headers @{ Origin = "http://localhost:5173" }
```

For headless or remote-browser workflows, paste only the final loopback callback URL
into the local callback endpoint after the browser redirects. This endpoint accepts
an OAuth authorization code and state, never an access token or refresh token:

```powershell
Invoke-RestMethod `
  -Method Post `
  -Uri "http://127.0.0.1:8765/v1/providers/openai-codex/callback" `
  -Headers @{ Origin = "http://localhost:5173"; "Content-Type" = "application/json" } `
  -Body '{"callback_url":"http://127.0.0.1:8765/codex/callback?code=REDACTED&state=REDACTED"}'
```

Do not paste, log, or record any URL containing tokens. The callback endpoint accepts
only the configured loopback host/path and rejects token-shaped fields.

Verify status through the GUI or the status endpoint. It must report only
non-secret state such as `signed_in`, `account`, and `expires_at`:

```powershell
Invoke-RestMethod `
  -Uri "http://127.0.0.1:8765/v1/providers/openai-codex/status" `
  -Headers @{ Origin = "http://localhost:5173" }
```

## Text And Streaming Tests

Select a model actually available to the test account. Do not assume that a
catalog example such as `chatgpt-4o` is entitled for every account.

Run a text test with:

```text
Reply with exactly: live codex oauth ok
```

Verify:

- The request uses the `provider:openai-codex` route.
- No API key is requested.
- The response is successful and contains the expected text.
- Logs contain no access or refresh token.

Run a streaming test with:

```text
Count from one to three.
```

Verify that the response contains compatible streaming chunks and ends with:

```text
data: [DONE]
```

## Tool Loop And Approval Tests

Use the disposable `temp/codex-live-project` directory.

### Read-only tool

1. Ask the model to list the current directory.
2. Confirm that OpenWorker receives the tool call.
3. Confirm that the UI shows the tool approval.
4. Approve the operation.
5. Confirm the tool runs locally through OpenWorker.
6. Confirm the tool result is sent back to the model.
7. Confirm the model produces a second, final response.

The Codex backend must not execute the OpenWorker tool itself.

### Approval-required tool

Ask the model to create `live-oauth-proof.txt` with exactly:

```text
codex oauth approval test
```

Verify that the file does not exist before approval, is created only after
approval, and is not created when the approval is rejected.

## Refresh And Expiry

Refresh is not live-verified merely because mocked refresh tests pass.

1. Record the non-secret OAuth status and expiry time.
2. Use a test account/token close to expiry, if available.
3. Send another text request after expiry.
4. Verify that the provider refreshes after a 401 and retries successfully.
5. Query status again and confirm that no token is returned.

If expiry cannot be observed safely, report:

> Refresh path covered by automated tests; live refresh not verified.

Do not edit the real SecretStore token by hand to simulate expiry unless its
format has been backed up and an explicit recovery procedure is available.

## Logout And Isolation

Sign out from the GUI or call:

```powershell
Invoke-RestMethod `
  -Method Post `
  -Uri "http://127.0.0.1:8765/v1/providers/openai-codex/logout" `
  -Headers @{ Origin = "http://localhost:5173" }
```

Verify:

- Codex status becomes `signed_out`.
- A subsequent Codex request requires sign-in.
- The ordinary `provider:openai` API-key provider remains unaffected.
- Other providers and connector login state remain unaffected.

## Evidence To Record

Record only:

- Repository commit and test date.
- Model ID, without credentials.
- Login/status result.
- Text JSON result.
- Streaming and `[DONE]` result.
- Read-only tool loop result.
- Approval/rejection result.
- Logout and provider-isolation result.
- Whether live refresh was verified.

Never record authorization URLs, access tokens, refresh tokens, bearer headers,
or raw HTTP logs containing secrets.

## Completion Criteria

The live test is complete only when the following are observed with a real
account:

- OAuth login and callback succeed.
- Text response succeeds.
- Streaming response terminates correctly.
- OpenWorker executes a read-only tool loop.
- Approval controls a write-capable tool.
- Tool result produces a second model turn.
- Logout and provider isolation succeed.
- Refresh is either observed successfully or explicitly marked unverified.

This runbook is manual and opt-in. It must not run in ordinary CI.
