"""Shared constants for the Codex OAuth provider.

Centralising these values avoids drift between the auth module, the provider
client, and the provider descriptor in the registry.

All constants have environment-variable overrides so the provider can be
pointed at a custom or updated OAuth/Responses endpoint without source edits.
The defaults are provisional: OpenAI has not documented the Codex OAuth
client/flow as a stable public API.  Set CODEX_EXPERIMENTAL=1 to acknowledge
that the defaults may change or stop working without notice.
"""

import os


def _env_str(name: str, default: str) -> str:
    val = os.environ.get(name, "")
    return val.strip() if val.strip() else default


# Audience for the OAuth token (used in token exchange).
CODEX_AUDIENCE = _env_str("CODEX_AUDIENCE", "https://api.openai.com/v1")

# Default Responses API endpoint (derived from audience).
CODEX_RESPONSES_ENDPOINT = f"{CODEX_AUDIENCE}/responses"

# Explicit, opt-in ChatGPT subscription transport.  These are configurable because
# this backend is not a public API; Responses remains the default public mode.
CODEX_TRANSPORT = _env_str("CODEX_TRANSPORT", "responses").lower()
CODEX_SUBSCRIPTION_ENDPOINT = _env_str(
    "CODEX_SUBSCRIPTION_ENDPOINT", "https://chatgpt.com/backend-api/codex/responses"
)
CODEX_SUBSCRIPTION_ORIGINATOR = _env_str("CODEX_SUBSCRIPTION_ORIGINATOR", "openworker")
# Public OpenAI Codex clients send this product marker on ChatGPT backend calls.
CODEX_SUBSCRIPTION_PRODUCT_SKU = "codex"

# OAuth domain for PKCE login / token exchange.
CODEX_AUTH_DOMAIN = _env_str("CODEX_AUTH_DOMAIN", "auth.openai.com")

# Scopes requested during the OAuth login.
CODEX_SCOPES = _env_str("CODEX_SCOPES", "openid profile email offline_access model.request")

# Token exchange endpoint.
CODEX_TOKEN_URL = f"https://{CODEX_AUTH_DOMAIN}/oauth/token"

# Authorize endpoint for the browser-based PKCE flow.
CODEX_AUTHORIZE_URL = f"https://{CODEX_AUTH_DOMAIN}/authorize"

# OAuth client identifier (platform client id — subject to change).
CODEX_CLIENT_ID = _env_str("CODEX_CLIENT_ID", "coderd")

# When the default OAuth/Responses values are treated as provisional/experimental.
# The provider and registry read this flag to surface "experimental" labels.
CODEX_EXPERIMENTAL = os.environ.get("CODEX_EXPERIMENTAL", "1").lower() in (
    "1",
    "true",
    "yes",
    "on",
)
