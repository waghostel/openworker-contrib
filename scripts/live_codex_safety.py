"""Side-effect-free redaction helpers for opt-in live Codex evidence."""

from __future__ import annotations

import urllib.parse


def redact(data) -> object:
    """Return a copy with credential and OAuth callback values masked."""
    sensitive_keys = {"authorization", "access_token", "refresh_token", "id_token"}
    if isinstance(data, dict):
        return {
            k: "<REDACTED>" if k.lower() in sensitive_keys else redact(v)
            for k, v in data.items()
        }
    if isinstance(data, list):
        return [redact(item) for item in data]
    if isinstance(data, str):
        value = data
        if value.lower().startswith("bearer "):
            return "Bearer <REDACTED>"
        if "?" in value and "://" in value:
            parsed = urllib.parse.urlsplit(value)
            query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
            sensitive_query = {"code", "state", "access_token", "refresh_token", "id_token"}
            if any(key.lower() in sensitive_query for key, _ in query):
                safe_query = [
                    (key, "<REDACTED>" if key.lower() in sensitive_query else val)
                    for key, val in query
                ]
                return urllib.parse.urlunsplit(parsed._replace(query=urllib.parse.urlencode(safe_query)))
        return value
    return data
