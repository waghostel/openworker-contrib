# Codex OAuth Live Test Runbook

This runbook verifies the real ChatGPT/Codex OAuth flow without placing real
credentials in CI, fixtures, logs, or pull requests.

## Preconditions

- Use a dedicated test account with the required ChatGPT/Codex entitlement.
- Run the server on loopback only. Do not expose it with `--host 0.0.0.0`.
- Use a disposable project directory under `temp/`.
- Confirm the OAuth contract is still provisional. The client ID, scopes,
  endpoints, and model IDs may change without notice.
- Do not paste authorization URLs, access tokens, refresh tokens, or bearer
  headers into tickets, chat, CI artifacts, or screenshots.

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
