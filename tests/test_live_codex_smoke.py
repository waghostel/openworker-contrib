from __future__ import annotations

from scripts.live_codex_safety import redact


def test_redact_scrubs_bearer_string():
    assert redact("Bearer live-secret") == "Bearer <REDACTED>"


def test_redact_scrubs_oauth_callback_query_string():
    value = redact("http://127.0.0.1:8765/codex/callback?code=secret&state=state&ok=1")
    assert value == "http://127.0.0.1:8765/codex/callback?code=%3CREDACTED%3E&state=%3CREDACTED%3E&ok=1"
