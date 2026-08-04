# Codex OAuth Contract

This document records the OAuth / Responses API contract the Codex provider currently
relies on.  Configuration is centralized in
[`coworker/providers/codex_config.py`](../coworker/providers/codex_config.py) and can be
replaced for custom endpoints or updated if the upstream contract changes.

> **Status: best-effort, not officially confirmed.** These values were reverse-engineered
> from the OpenAI ChatGPT/Codex PKCE flow, public documentation, and production
> observations. They may change without notice. No OpenAI representative has confirmed or
> documented this as a stable contract.

## Upstream Verification State (2026-08-04)

This repository does not contain an authoritative OpenAB source checkout or a
versioned upstream contract reference for the private ChatGPT subscription
transport. The public OpenAI Codex repository does provide partial evidence:
`codex-rs/chatgpt/src/chatgpt_client.rs` requires Codex backend auth and an
account ID and sends `OAI-Product-Sku: codex` plus JSON content type. It does
not publish the exact inference POST path/body or entitlement catalog needed
by this adapter. Public repository search did not identify a source that can
be authoritative for those remaining details.

References:

- https://github.com/openai/codex/blob/main/codex-rs/chatgpt/src/chatgpt_client.rs
- https://github.com/openai/codex/blob/main/codex-rs/login/src/token_data.rs

Accordingly, the subscription endpoint, `Originator` value, account header,
model IDs, and request fields remain explicit opt-in configuration. Local
fixtures validate only the adapter's isolation and mapping behavior; they do
not validate the private service contract. Do not promote these values to
unconditional defaults without an authorized live request and a dated,
redacted evidence record.

---

## OAuth Endpoints

| Parameter        | Value (default)                                  | Source / Notes                                |
|------------------|--------------------------------------------------|-----------------------------------------------|
| Client ID        | `coderd`                                         | Extracted from OpenAI Codex PKCE authorize URL. Subject to change; undocumented. |
| Scopes           | `openid profile email offline_access model.request` | `model.request` grants access to the Responses API. `offline_access` enables refresh tokens. |
| Audience         | `https://api.openai.com/v1`                      | Sent ONLY as the `audience` query param of the PKCE authorize URL (`begin_login`). The token exchange (`complete_login`) and token refresh (`_refresh`) POST **no** `audience` field — they send `grant_type`, `client_id`, `code`/`code_verifier`/`redirect_uri` or `refresh_token` respectively. |
| Authorize URL    | `https://auth.openai.com/authorize`              | PKCE login redirect.                          |
| Token URL        | `https://auth.openai.com/oauth/token`            | Code exchange + refresh.                      |

## Local Callback API

`POST /v1/providers/openai-codex/callback` supports a browser running outside the
desktop webview. The body may contain `callback_url`, or the non-secret OAuth
parameters `code` and `state`. A callback URL must use the configured loopback host
and `/codex/callback` path. Access tokens, refresh tokens, and arbitrary token fields
are rejected; this endpoint never returns credential material.

## Responses API

| Property           | Value (default)                                       | Notes                                         |
|--------------------|-------------------------------------------------------|-----------------------------------------------|
| Endpoint           | `https://api.openai.com/v1/responses`                 | Derives from audience + `/responses`.         |
| Auth header        | `Authorization: Bearer <access_token>`                | OAuth 2.0 Bearer token.                       |
| Content-Type       | `application/json`                                    |                                               |
| Token source       | `access_token()` from `codex_auth.py`                 | Resolved via PKCE flow or refresh.            |
| Token type         | OAuth 2.0 access token (JWT)                          | No API key; gates access to the Responses API. |

## Required Headers

Every request to the Responses API carries:

```
Authorization: Bearer <oauth-access-token>
Content-Type: application/json
```

The `Content-Type: application/json` header is sent on **every** Responses API
request — streaming and non-streaming alike — because the provider always builds
the request with an explicit header map (`_headers()` in `codex_provider.py`).

## Relied-Upon SSE Events

The streaming parser (`_parse_stream` in `codex_provider.py`) recognises these event
types (with or without a `response.` prefix):

| Event                           | Purpose                                    |
|---------------------------------|--------------------------------------------|
| `output_text.delta`             | Text content delta                         |
| `reasoning.delta`               | Reasoning / thinking delta                 |
| `reasoning_summary.delta`       | Reasoning summary delta (alt name)         |
| `reasoning_summary_text.delta`  | Reasoning summary delta (alt name)         |
| `output_item.added`             | New output item (function_call, reasoning) |
| `output_item.done`              | Output item completed                      |
| `function_call_arguments.delta` | Tool-call argument JSON delta              |
| `function_call_arguments.done`  | Tool-call arguments complete               |
| `completed`                     | Response completed (carries status/metadata) |
| `error`                         | Stream error                               |

The `[DONE]` sentinel terminates the stream.

## Relied-Upon Request Body Fields

| Field             | Type                   | Notes                                    |
|-------------------|------------------------|------------------------------------------|
| `model`           | `str`                  | Required. Model ID, e.g. `chatgpt-4o`.  |
| `input`           | `list[dict]`           | Array of `message`, `function_call`, `function_call_output` items. |
| `instructions`    | `str` (optional)       | System prompt / developer message.       |
| `tools`           | `list[dict]` (optional)| Function tool schemas.                   |
| `tool_choice`     | `str` or `dict` (optional)| Tool selection mode.                  |
| `stream`          | `bool` (optional)      | SSE streaming flag.                      |
| `temperature`     | `float` (optional)     | Sampler parameter.                       |
| `max_output_tokens`| `int` (optional)      | Token limit.                             |

## Relied-Upon Response Body Fields (non-streaming)

| Field    | Type            | Notes                                    |
|----------|-----------------|------------------------------------------|
| `id`     | `str`           | Response ID.                             |
| `model`  | `str`           | Model used.                              |
| `status` | `str`           | `completed`, `incomplete`, or `failed`.  |
| `output` | `list[dict]`    | Output items (message, function_call, reasoning). |
| `usage`  | `dict` (optional)| Token usage stats.                      |
| `incomplete_details` | `dict` (optional) | Present when `status == "incomplete"`. |

## Input Item Types

The provider constructs these input item types from the canonical message history:

### `message`
```json
{
  "type": "message",
  "role": "user",
  "content": [{"type": "input_text", "text": "hello"}]
}
```

### `function_call` (output item, sent as assistant context for round 2+)
```json
{
  "type": "function_call",
  "id": "fc_123",
  "call_id": "call_abc",
  "name": "write_file",
  "arguments": "{\"path\": \"...\", \"content\": \"...\"}",
  "status": "completed"
}
```

### `function_call_output` (tool result)
```json
{
  "type": "function_call_output",
  "call_id": "call_abc",
  "output": "{\"path\": \"greeting.txt\"}"
}
```

## Known Gaps / Undocumented Behaviour

- **Client ID (`coderd`)**: Not listed in any public OpenAI OAuth documentation. Derived
  from the PKCE authorize URL query parameter. Subject to change without notice.
- **Scope `model.request`**: Required for Responses API access; not part of the standard
  OpenAI API key scopes.
- **Token expiry / refresh**: The access token lifetime is not formally documented. The
  provider retries on HTTP 401 and calls the token-resolver to trigger a refresh.
- **Endpoint entitlement**: Access to `chatgpt-4o` and other Codex models is
  account-entitlement-dependent. The token may validate but model availability may differ
  per account tier.
- **Model IDs**: Model identifiers like `chatgpt-4o` are not part of a published
  catalogue. They may be renamed, deprecated, or gated behind different entitlement tiers.

## Configuration Overrides

All defaults are overridable via environment variables. This lets the provider
adapt to upstream contract changes or custom endpoints without source edits.
Changing the OAuth constants requires a process restart; the values are read
once when `codex_config.py` is imported.

| Env var              | Override                                                                 | Default                                      |
|----------------------|--------------------------------------------------------------------------|----------------------------------------------|
| `CODEX_API_BASE`     | Override the Responses API base URL (runtime, env-gated)                 | `https://api.openai.com/v1/responses`        |
| `CODEX_AUDIENCE`     | OAuth audience / Responses API prefix                                    | `https://api.openai.com/v1`                  |
| `CODEX_AUTH_DOMAIN`  | OAuth authorize/token domain                                             | `auth.openai.com`                            |
| `CODEX_SCOPES`       | OAuth scopes requested during PKCE login                                 | `openid profile email offline_access model.request` |
| `CODEX_CLIENT_ID`    | OAuth client ID                                                          | `coderd`                                     |
| `CODEX_EXPERIMENTAL` | Mark the provider as experimental in the registry/GUI (`1/true/yes/on`) | `1` (experimental)                            |
| `CODEX_TRANSPORT` | Explicit transport: `responses` (default) or opt-in `subscription` | `responses` |
| `CODEX_SUBSCRIPTION_ENDPOINT` | ChatGPT backend URL (undocumented; fixture/live validation required) | `https://chatgpt.com/backend-api/codex/responses` |
| `CODEX_SUBSCRIPTION_ORIGINATOR` | Subscription `Originator` header | `openworker` |

Subscription mode sends `store: false`, `Originator`, and (when supplied by the
profile) `ChatGPT-Account-Id`. It also sends `OAI-Product-Sku: codex`, matching
the public OpenAI Codex client source (`codex-rs/chatgpt/src/chatgpt_client.rs`,
retrieved 2026-08-04). It is deliberately separate from public Responses mode
and is not live-validated by this project; endpoint and originator are safe,
replaceable defaults rather than claims about a documented contract.

The public Codex login source also parses `https://api.openai.com/auth`
claims including `chatgpt_account_id`, `chatgpt_plan_type`, and
`chatgpt_user_id`; the local profile parser accepts these explicit claims as
non-secret metadata while keeping entitlement/readiness dependent on a
successful model transport request.

`CODEX_API_BASE` and `CODEX_AUDIENCE` both influence the final Responses API
URL: `CODEX_API_BASE` wins if set, otherwise the endpoint is
`${CODEX_AUDIENCE}/responses`.

To use a custom endpoint, set `CODEX_API_BASE` to your desired base URL (e.g.
`https://custom.example.com/v1`) and verify the endpoint is HTTPS.  The hostname
must match one in the allowlist (settable via the same env var).  Setting a
custom endpoint leaks the OAuth bearer token to that server — only use endpoints
you fully trust.

---

*Last updated: 2026-08-01. Central config file: `coworker/providers/codex_config.py`.*
