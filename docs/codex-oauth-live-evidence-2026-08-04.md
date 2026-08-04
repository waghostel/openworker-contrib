# Codex OAuth Live Evidence Ledger

Date: 2026-08-04
Status: NOT RUN
Account: not provided
Environment: local repository validation only

This ledger intentionally records that the authorized live run has not been
performed. It is not evidence of OAuth success, entitlement, or subscription
inference. Do not replace `NOT RUN` with `PASS` without a redacted run against
an explicitly authorized disposable account.

| Gate | Status | Required evidence |
| --- | --- | --- |
| Browser or headless OAuth callback | NOT RUN | Redacted callback completion and status transition |
| Credential profile isolation | NOT RUN | Redacted profile identity/revision observations |
| Subscription text inference without API key | NOT RUN | Redacted HTTP status/model result |
| Subscription streaming without API key | NOT RUN | Redacted completed stream evidence |
| Entitlement/model catalog | NOT RUN | Redacted account-specific model observations |
| Read-only tool turn | NOT RUN | Redacted tool completion evidence |
| Approval-controlled tool turn | NOT RUN | Redacted blocked-then-approved evidence |
| Logout and account switch | NOT RUN | Redacted status/header isolation evidence |
| Refresh/expiry rotation | NOT RUN | Redacted refresh outcome; no token values |

## Local Evidence Already Verified

- Codex/server targeted suite: 260 passed.
- Combined Codex/server/router targeted suite: 307 passed.
- CI-equivalent backend command (including secrets/provider verification and
  live redaction tests): 332 passed.
- GUI suite: 93 passed.
- Windows rotating-refresh subprocess test: 1 passed locally.
- Dry-run smoke: 19/19 passed with a scripted provider only.
- Live redaction tests: 2 passed.
- Refresh/login/logout/401 race subset: 48 passed.

These local results do not satisfy the real no-key inference or private
upstream-contract gates. Follow `docs/codex-oauth-live-test.md` and append a
new dated ledger only after the authorized run completes.
