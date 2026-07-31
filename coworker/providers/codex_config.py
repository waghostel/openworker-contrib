"""Shared constants for the Codex OAuth provider.

Centralising these values avoids drift between the auth module, the provider
client, and the provider descriptor in the registry.
"""

# Audience for the OAuth token (used in token exchange).
CODEX_AUDIENCE = "https://api.openai.com/v1"

# Default Responses API endpoint (derived from audience).
CODEX_RESPONSES_ENDPOINT = f"{CODEX_AUDIENCE}/responses"

# OAuth domain for PKCE login / token exchange.
CODEX_AUTH_DOMAIN = "auth.openai.com"

# Scopes requested during the OAuth login.
CODEX_SCOPES = "openid profile email offline_access model.request"

# Token exchange endpoint.
CODEX_TOKEN_URL = f"https://{CODEX_AUTH_DOMAIN}/oauth/token"

# Authorize endpoint for the browser-based PKCE flow.
CODEX_AUTHORIZE_URL = f"https://{CODEX_AUTH_DOMAIN}/authorize"

# OAuth client identifier (platform client id — subject to change).
CODEX_CLIENT_ID = "coderd"
