# Codex OAuth Live Evidence Template

Use this template only for an explicitly authorized disposable test account.
Keep it separate from ordinary CI artifacts and do not paste credentials into
the report.

## Run Metadata

| Field | Value |
|---|---|
| Date (UTC) | `YYYY-MM-DD` |
| OpenWorker revision | `<git revision>` |
| Codex/OpenAI client source revision | `<source revision or URL>` |
| Transport mode | `subscription` |
| Endpoint host only | `<host, no path if sensitive>` |
| Model | `<entitled model id>` |
| Account identifier | `<redacted fingerprint or omitted>` |

## Results

Record only status, category, timing, and redacted diagnostics.

| Check | Result | Evidence |
|---|---|---|
| Browser login reaches callback | `pass/fail/unverified` | `<status code and redacted callback state>` |
| Status changes after token exchange | `pass/fail/unverified` | `<signed_in transition>` |
| Explicit subscription model selected | `pass/fail/unverified` | `<model id>` |
| Non-stream text without API key | `pass/fail/unverified` | `<HTTP status, elapsed ms>` |
| Streaming without API key | `pass/fail/unverified` | `<terminal event, elapsed ms>` |
| Read-only tool through TurnEngine | `pass/fail/unverified` | `<tool name, second-turn result>` |
| Approval-controlled tool blocked/approved | `pass/fail/unverified` | `<approval event and result>` |
| Logout removes active profile | `pass/fail/unverified` | `<signed_out status>` |
| Refresh/expiry behavior | `pass/fail/unverified` | `<redacted category or skipped>` |

## Security Review

- [ ] No access token appears in the report.
- [ ] No refresh token appears in the report.
- [ ] No authorization code or PKCE verifier appears in the report.
- [ ] No bearer header or complete authorization URL appears in the report.
- [ ] No raw upstream response or account identifier appears in the report.
- [ ] Temporary state and sandbox directories were deleted after the run.

## Verdict

Use exactly one:

- `subscription transport verified for this account/model`
- `OAuth callback verified; subscription transport remains unverified`
- `live validation failed: <safe error category>`
- `live validation not run`

Never promote the endpoint, model catalog, or readiness default based only on a
fixture, dry-run, or a successful OAuth callback.
