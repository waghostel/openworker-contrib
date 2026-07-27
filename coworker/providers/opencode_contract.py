"""OpenCode Go / Zen contract — verified against upstream API documentation.

This module records every detail of the OpenCode API contract so tests and provider
code can reference a shared source of truth rather than repeating literals.

Verified against opencode.ai documentation (2026-07-25).
"""

# -- base URLs ------------------------------------------------------------------
OPCODE_GO_ENDPOINT = "https://opencode.ai/zen/go/v1"
OPCODE_ZEN_ENDPOINT = "https://opencode.ai/zen/v1"

# -- auth -----------------------------------------------------------------------
# Header: Authorization: Bearer <key>
# Key source: https://opencode.ai/auth
# Env var: OPENCODE_API_KEY
SHARED_ENV_KEY = "OPENCODE_API_KEY"
DETECT_PREFIX = "oc_"

# -- verification ---------------------------------------------------------------
# GET <endpoint>/models with Bearer auth returns 200 on success, 401/403 on bad key.
VERIFY_PATH = "/models"

# -- model-to-transport mapping -------------------------------------------------
# All models currently use OpenAI-compatible transport (/chat/completions).
# Qwen and MiniMax also offer Anthropic-compatible (/messages) endpoints per
# upstream docs, but the Anthropic transport is not yet implemented — all models
# fall back to OpenAI transport for now.

TRANSPORT_OPENAI = "openai"    # OpenAI SDK chat.completions
TRANSPORT_ANTHROPIC = "anthropic"  # Anthropic SDK messages (reserved for future use)
GO_MODEL_TRANSPORT: dict[str, str] = {model: TRANSPORT_OPENAI for model in [
    "grok-4.5",
    "kimi-k3",
    "kimi-k2.7-code",
    "kimi-k2.6",
    "kimi-k2.5",
    "glm-5.2",
    "glm-5.1",
    "glm-5",
    "mimo-v2.5-pro",
    "mimo-v2.5",
    "mimo-v2-pro",
    "mimo-v2-omni",
    "deepseek-v4-pro",
    "deepseek-v4-flash",
    "hy3",
    "hy3-preview",
    "qwen3.7-max",
    "qwen3.7-plus",
    "qwen3.6-plus",
    "qwen3.5-plus",
    "minimax-m3",
    "minimax-m2.7",
    "minimax-m2.5",
]}

# Zen exposes only the verified Go-overlap subset (models present in BOTH endpoints).
ZEN_MODELS = {k for k in GO_MODEL_TRANSPORT if k in {
    "grok-4.5", "glm-5.2", "glm-5.1", "glm-5",
    "kimi-k2.7-code", "kimi-k2.6", "kimi-k2.5",
    "deepseek-v4-pro", "deepseek-v4-flash",
    "minimax-m3", "minimax-m2.7",
    "qwen3.7-max", "qwen3.7-plus", "qwen3.6-plus", "qwen3.5-plus",
}}

# Zen Free models — Zen-ONLY, not available on Go. Time-limited availability (2026-07-25).
# Free of charge, no Zen balance required.
# Privacy caveat: All Zen Free models are labeled "data may be retained" as a
# conservative notice. Upstream docs for big-pickle, north-mini-code-free, and
# nemotron-3-ultra-free specifically note prompt retention for training.
ZEN_FREE_MODELS: dict[str, str] = {model: TRANSPORT_OPENAI for model in [
    "big-pickle",
    "deepseek-v4-flash-free",
    "mimo-v2.5-free",
    "laguna-s-2.1-free",
    "ling-3.0-flash-free",
    "north-mini-code-free",
    "nemotron-3-ultra-free",
]}

# -- capabilities (conservative) ------------------------------------------------
# Tools: verified
# Parallel tool calls: verified
# Streaming: verified
# Vision: not verified on shared endpoint
# PDF: not verified on shared endpoint
# Reasoning: supported (DeepSeek-style reasoning_content)

# -- streaming event format -----------------------------------------------------
# OpenAI-compat: SSE with standard delta choices (all models use this transport).
# Anthropic-compat SSE is reserved for future use.
