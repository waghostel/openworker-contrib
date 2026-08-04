#!/usr/bin/env python3
"""Live OAuth smoke test for the Codex provider (OPT-IN ONLY — never runs in CI).

Usage:
    # LIVE run (real OAuth traffic; tokens from env vars, never pasted into the
    # script — see docs/codex-oauth-contract.md):
    set CODEX_ACCESS_TOKEN=eyJ...   # Windows
    # export CODEX_ACCESS_TOKEN=eyJ...  # POSIX

    set COWORKER_LIVE_SMOKE=1
    python scripts/live_codex_smoke.py

    # DRY-RUN (no credentials, no network — a scripted provider walks the same
    # steps so the script's own logic and cleanup can be validated offline):
    set CODEX_SMOKE_DRY_RUN=1
    python scripts/live_codex_smoke.py

    Optional extras:
      CODEX_REFRESH_TOKEN=...  # also exercise the REAL refresh path (see Step 4)
      CODEX_SMOKE_MODEL=...    # override the model (default chatgpt-4o)
       CODEX_TRANSPORT=subscription  # explicit opt-in ChatGPT subscription transport
       CODEX_SUBSCRIPTION_ENDPOINT=...  # optional private backend URL override
       CODEX_SUBSCRIPTION_ORIGINATOR=... # optional Originator override
       CODEX_ACCOUNT_ID=...       # optional explicit account header value
       CODEX_API_BASE=...         # override the public Responses API base URL (HTTPS only)

What it covers (all through the REAL production harness — TurnEngine +
CodexProvider + codex_auth — no raw hand-rolled API calls):
    - Model readiness: a streamed text turn via the real engine
    - A read-only tool (read_file): auto-allowed by the permission engine,
      executed, and its result submitted back for a SECOND model turn
    - A genuine approval step: the model's write_file proposal is gated by the
      permission engine, the smoke's approver is invoked, and the approved tool
      runs and its result drives a second model turn
    - The real refresh path: force token expiry via codex_auth.clear_token and
      resolve again through codex_auth.access_token, which performs the actual
      refresh-token POST. Requires CODEX_REFRESH_TOKEN; without it the step is
      skipped with instructions (manual-only) instead of faked.

    In DRY-RUN mode (CODEX_SMOKE_DRY_RUN=1) the same steps run against a
    deterministic scripted provider — no HTTP, no real tokens. The live
    provider/refresh paths are NOT exercised there (they are covered by unit
    tests); the point is to validate the smoke's own step flow, its approval
    boundary, and its cleanup on every exit path. A FAKE token is still seeded
    into the temp SecretStore so the token-bearing state-dir cleanup is proven.

    The script prints progress to stderr; tokens are never printed.

SAFETY:
    - Tokens come from env vars only (CODEX_ACCESS_TOKEN / CODEX_REFRESH_TOKEN).
    - They are NEVER printed, logged, or persisted beyond a private temp state
      dir that is deleted on exit (the developer's real SecretStore is never
      touched — COWORKER_STATE_DIR is redirected to temp). Cleanup runs in a
      try/finally, so an exception, a failed step, or Ctrl-C still removes the
      token-bearing state dir.
    - The script refuses to run unless COWORKER_LIVE_SMOKE=1 is set (live mode)
      and refuses to run in CI environments (CI / GITHUB_ACTIONS / ...).
    - The approver only approves the intended write_file tool — and only for
      the exact hello.txt / "world" write Step 3 asks for. Any other write
      target or any other tool proposal (shell, web, connectors) is denied.
    - All file operations happen inside a temp sandbox.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

# Make the repo's `coworker` package importable when run as
# `python scripts/live_codex_smoke.py` from anywhere.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.live_codex_safety import redact

# ── Guard 1: never in CI ────────────────────────────────────────────────────
# Refuse to run when any CI environment is detected: a live smoke must never
# fire real OAuth/API traffic from an automated pipeline.
_CI_ENV_VARS = (
    "CI",
    "GITHUB_ACTIONS",
    "GITHUB_WORKFLOW",
    "GITLAB_CI",
    "JENKINS_URL",
    "CIRCLECI",
    "TRAVIS",
    "BUILDKITE",
    "TF_BUILD",
    "APPVEYOR",
    "TEAMCITY_VERSION",
    "DRONE",
    "GITEA_ACTIONS",
    "BITBUCKET_BUILD_NUMBER",
    "CODEBUILD_BUILD_ID",
    "SYSTEM_TEAMFOUNDATIONSERVERURI",
    "COWORKER_CI",
)
_detected_ci = sorted(v for v in _CI_ENV_VARS if os.environ.get(v))
if _detected_ci:
    print(
        f"ERROR: refusing to run a LIVE smoke in a CI environment "
        f"(detected: {', '.join(_detected_ci)}).",
        file=sys.stderr,
    )
    sys.exit(2)

# ── Dry-run flag: scripted provider, no credentials/network ──────────────────
# Deliberately read before the live-only guards below: dry-run skips them.
DRY_RUN = os.environ.get("CODEX_SMOKE_DRY_RUN") == "1"

# ── Guard 2: opt-in only (live mode) ─────────────────────────────────────────
if not DRY_RUN and os.environ.get("COWORKER_LIVE_SMOKE") != "1":
    print(
        "ERROR: This script makes LIVE API calls. Set COWORKER_LIVE_SMOKE=1 to confirm.",
        file=sys.stderr,
    )
    sys.exit(1)

# ── Credential source — explicit only, never printed ─────────────────────────
# Dry-run never needs a token. Live mode accepts either an explicitly supplied token
# or an explicitly supplied SecretStore state directory; it never reads the default
# developer state implicitly.
SOURCE_STATE_DIR = os.environ.get("CODEX_LIVE_SOURCE_STATE_DIR", "").strip()
if not DRY_RUN:
    token = os.environ.get("CODEX_ACCESS_TOKEN")
    if not token and not SOURCE_STATE_DIR:
        print(
            "ERROR: Set CODEX_ACCESS_TOKEN or CODEX_LIVE_SOURCE_STATE_DIR explicitly. "
            "The latter copies the Codex profile from an authorized state directory "
            "into a temporary smoke sandbox.",
            file=sys.stderr,
        )
        sys.exit(1)
else:
    token = "dry-run-fake-token"
refresh_token = os.environ.get("CODEX_REFRESH_TOKEN", "").strip() or None

# ── Config ────────────────────────────────────────────────────────────────────
MODEL = os.environ.get("CODEX_SMOKE_MODEL", "chatgpt-4o")
# Work in a temp sandbox so no real files are touched, and redirect the secret
# store to temp so the smoke never reads/writes the developer's real state.
SANDBOX = Path(tempfile.mkdtemp(prefix="codex-smoke-"))
STATE_DIR = Path(tempfile.mkdtemp(prefix="codex-smoke-state-"))
os.environ["COWORKER_STATE_DIR"] = str(STATE_DIR)

ok = 0
fail = 0


def step(n: int, label: str) -> None:
    """Mark the start of a test step."""
    print(f"\n=== Step {n}: {label} ===", file=sys.stderr)


def check(condition: bool, msg: str) -> None:
    global ok, fail
    if condition:
        print(f"  ✓ {msg}", file=sys.stderr)
        ok += 1
    else:
        print(f"  ✗ {msg}", file=sys.stderr)
        fail += 1


def _cleanup() -> None:
    """Remove the temp sandbox and the token-bearing temp state dir, and undo the
    env redirect. Runs from a try/finally so EVERY exit path — normal finish,
    a failed step, an exception, or Ctrl-C — leaves nothing behind."""
    shutil.rmtree(SANDBOX, ignore_errors=True)
    shutil.rmtree(STATE_DIR, ignore_errors=True)
    os.environ.pop("COWORKER_STATE_DIR", None)


# ── Real provider / harness wiring ───────────────────────────────────────────
# Build the same wiring registry._build_codex produces: a CodexProvider whose
# token resolver is codex_auth.access_token (real refresh on expiry) and whose
# 401-retry clears the stored expiry via codex_auth.clear_token.
from coworker.agent import build_engine  # noqa: E402
from coworker.agents.cowork import cowork_agent  # noqa: E402
from coworker.engine import ApprovalOutcome, PermissionRequest  # noqa: E402
from coworker.permissions import Mode  # noqa: E402
from coworker.providers import (  # noqa: E402
    AssistantTurn,
    ModelCapabilities,
    ProviderClient,
    StreamChunk,
    ToolCall,
)
from coworker.providers.codex_auth import (  # noqa: E402
    CODEX_PROFILE,
    access_token,
    clear_token,
    status,
)
from coworker.providers.codex_provider import CodexProvider  # noqa: E402
from coworker.secrets import SecretStore  # noqa: E402

secrets = SecretStore()


# ── Scripted provider (dry-run mode only) ─────────────────────────────────────
class _ScriptedProvider(ProviderClient):
    """Deterministic provider for CODEX_SMOKE_DRY_RUN: walks the same tool flow a
    live model would, without any network or tokens. The engine's real tool
    registry executes the actual read_file/write_file tools; this provider only
    decides which calls to propose and what the final answers say. The live
    provider/refresh paths are intentionally NOT exercised here (unit-tested)."""

    def capabilities(self, model: str) -> ModelCapabilities:
        return ModelCapabilities(tools=True, streaming=True)

    def complete(self, *, model, messages, tools=None, **settings) -> AssistantTurn:
        last = None
        for chunk in self.stream(
            model=model, messages=messages, tools=tools, **settings
        ):
            last = chunk
        return (last.turn if last is not None else None) or AssistantTurn(
            text="OK", finish_reason="stop"
        )

    def stream(self, *, model, messages, tools=None, **settings):
        # A tool-result message means the proposed tool already ran: answer based
        # on which result came back (the content carries the file's text / name).
        tool_msgs = [m for m in messages if m.get("role") == "tool"]
        if tool_msgs:
            joined = " ".join(str(m.get("content", "")) for m in tool_msgs)
            if "smoke seed content 42" in joined:
                yield StreamChunk(
                    turn=AssistantTurn(text="SMOKE_READ_DONE", finish_reason="stop")
                )
            elif "hello.txt" in joined:
                yield StreamChunk(
                    turn=AssistantTurn(text="SMOKE_WRITE_DONE", finish_reason="stop")
                )
            else:
                yield StreamChunk(
                    turn=AssistantTurn(text="OK", finish_reason="stop")
                )
            return
        # No tool result yet: propose the step's tool call from the prompt.
        user_text = " ".join(
            str(m.get("content", "")) for m in messages if m.get("role") == "user"
        )
        if "read_file" in user_text and "seed.txt" in user_text:
            call = ToolCall(
                id="call_read", name="read_file", arguments={"path": "seed.txt"}
            )
        elif "write_file" in user_text and "hello.txt" in user_text:
            call = ToolCall(
                id="call_write",
                name="write_file",
                arguments={"path": "hello.txt", "content": "world"},
            )
        else:
            yield StreamChunk(turn=AssistantTurn(text="OK", finish_reason="stop"))
            return
        yield StreamChunk(
            turn=AssistantTurn(tool_calls=[call], finish_reason="tool_calls")
        )


# Count provider.stream calls and remember the exact messages each round was
# sent — this is how the smoke proves a tool result was submitted and a SECOND
# model turn was requested (not just a single one-shot call).
stream_calls = {"count": 0, "messages": []}
approval_requests: list[dict] = []

# The approver for the read-only step: deny everything (reads never reach it —
# the permission engine auto-allows low-risk tools; any OTHER proposal is
# refused, keeping the smoke read-only).
async def _deny_all(_request: PermissionRequest) -> ApprovalOutcome:
    return ApprovalOutcome.DENY


# The approver for the approval step: the ONLY proposal it approves is the exact
# Step-3 sandbox write — write_file targeting hello.txt with content "world".
# Any other write target, and any other tool (shell, web, connectors), is
# denied, so a successful approval genuinely proves the approval boundary.
async def _approve_only_write(request: PermissionRequest) -> ApprovalOutcome:
    args = dict(request.arguments or {})
    approval_requests.append(
        {
            "tool_name": request.tool_name,
            "arguments": args,
            "reason": request.reason,
        }
    )
    if request.tool_name != "write_file":
        return ApprovalOutcome.DENY
    target = Path(str(args.get("path", "")))
    if target.name == "hello.txt" and args.get("content") == "world":
        return ApprovalOutcome.ONCE
    return ApprovalOutcome.DENY


def _summary(events) -> dict:
    """Condense engine events into the facts the checks assert on."""
    tool_finished = []
    permission_required = []
    errors = []
    assistant_texts = []
    turn_end_status = None
    for ev in events:
        t = ev.type.value
        if t == "assistant_message":
            text = (ev.data or {}).get("text") or ""
            if text:
                assistant_texts.append(text)
        elif t == "tool_finished":
            tool_finished.append(
                (ev.data.get("name", ""), ev.data.get("status", ""))
            )
        elif t == "permission_required":
            permission_required.append(
                (ev.data.get("name", ""), ev.data.get("reason", ""))
            )
        elif t == "error":
            errors.append(ev.data)
        elif t == "turn_end":
            turn_end_status = ev.data.get("status", "")
    return {
        "tool_finished": tool_finished,
        "permission_required": permission_required,
        "errors": errors,
        "assistant_texts": assistant_texts,
        "turn_end_status": turn_end_status,
    }


def _last_text(events) -> str:
    texts = _summary(events)["assistant_texts"]
    return texts[-1] if texts else ""


async def _run_turn(engine, prompt: str) -> list:
    events = []
    async for event in engine.run(prompt):
        events.append(event)
    return events


def main() -> None:
    global token, refresh_token
    # Copy only the Codex profile into the temporary store. The source path is
    # explicit, never modified, and is discarded from the smoke process afterward.
    if SOURCE_STATE_DIR and not DRY_RUN:
        source = SecretStore(Path(SOURCE_STATE_DIR) / "secrets.json")
        source_profile = source.get(CODEX_PROFILE)
        if not isinstance(source_profile, dict) or not source_profile.get("access_token"):
            print("ERROR: no usable Codex OAuth profile found in CODEX_LIVE_SOURCE_STATE_DIR.", file=sys.stderr)
            return
        allowed = {"type", "enabled", "access_token", "refresh_token", "expires", "account_id", "credential_revision"}
        profile = {key: value for key, value in source_profile.items() if key in allowed}
        token = profile["access_token"]
        refresh_token = profile.get("refresh_token")
    else:
        profile = {
            "type": "oauth",
            "enabled": True,
            "access_token": token,
            "expires": time.time() + 3600,
        }
        if refresh_token:
            profile["refresh_token"] = refresh_token
    secrets.put(CODEX_PROFILE, profile)

    if DRY_RUN:
        provider = _ScriptedProvider()
        print(
            "  ~ DRY-RUN mode: scripted provider, no network, no real tokens.",
            file=sys.stderr,
        )
    else:
        base_url = os.environ.get("CODEX_API_BASE", "").strip() or None
        transport = os.environ.get("CODEX_TRANSPORT", "responses").strip().lower()
        provider_kwargs: dict = {}
        if base_url:
            provider_kwargs["base_url"] = base_url
        provider_kwargs["transport"] = transport
        subscription_endpoint = os.environ.get("CODEX_SUBSCRIPTION_ENDPOINT", "").strip()
        if subscription_endpoint:
            provider_kwargs["subscription_endpoint"] = subscription_endpoint
        originator = os.environ.get("CODEX_SUBSCRIPTION_ORIGINATOR", "").strip()
        if originator:
            provider_kwargs["subscription_originator"] = originator
        account_id = os.environ.get("CODEX_ACCOUNT_ID", "").strip()
        if account_id:
            provider_kwargs["account_id"] = account_id
        provider = CodexProvider(
            token_resolver=lambda: access_token(secrets),
            default_model=MODEL,
            codex_clear_token=lambda: clear_token(secrets),
            **provider_kwargs,
        )

    stream_calls["count"] = 0
    stream_calls["messages"] = []
    _original_stream = provider.stream

    def _counting_stream(*, model: str, messages: list, tools=None, **settings):
        stream_calls["count"] += 1
        stream_calls["messages"].append([dict(m) for m in messages])
        yield from _original_stream(
            model=model, messages=messages, tools=tools, **settings
        )

    provider.stream = _counting_stream  # type: ignore[method-assign]

    # ──────────────────────────────────────────────────────────────────────────
    # Step 1: Model readiness via the real harness (streamed text turn)
    # ──────────────────────────────────────────────────────────────────────────
    step(1, "Model readiness — streamed text turn through the real engine")
    engine1 = build_engine(
        agent=cowork_agent(),
        workspace=SANDBOX,
        model=MODEL,
        mode=Mode.INTERACTIVE,
        provider=provider,
        approver=_deny_all,
        max_iterations=4,
    )
    events1 = asyncio.run(_run_turn(engine1, "Reply with the word OK and nothing else."))
    s1 = _summary(events1)
    text1 = _last_text(events1)
    check(not s1["errors"], f"no engine errors (got {redact(s1['errors'])})")
    check(bool(text1), f"model produced a final answer")
    check("OK" in text1.upper(), f"answer mentions OK: {text1!r}")

    # ──────────────────────────────────────────────────────────────────────────
    # Step 2: Read-only tool — auto-allowed, executed, result round-tripped
    # ──────────────────────────────────────────────────────────────────────────
    step(2, "Read-only tool (read_file) — auto-allowed + second model turn")
    (SANDBOX / "seed.txt").write_text("smoke seed content 42", encoding="utf-8")
    stream_calls["count"] = 0
    stream_calls["messages"] = []
    engine2 = build_engine(
        agent=cowork_agent(),
        workspace=SANDBOX,
        model=MODEL,
        mode=Mode.INTERACTIVE,
        provider=provider,
        approver=_deny_all,
        max_iterations=6,
    )
    events2 = asyncio.run(
        _run_turn(
            engine2,
            "Read the file seed.txt in the workspace using the read_file tool. "
            "After reading it, reply with the exact text: SMOKE_READ_DONE",
        )
    )
    s2 = _summary(events2)
    read_finished = [
        (name, st)
        for name, st in s2["tool_finished"]
        if name == "read_file" and st in ("ok", "success")
    ]
    check(not s2["errors"], f"no engine errors (got {redact(s2['errors'])})")
    check(
        bool(read_finished),
        f"read_file executed successfully (finished events: {s2['tool_finished']})",
    )
    read_approvals = [
        name for name, _reason in s2["permission_required"] if name == "read_file"
    ]
    check(
        not read_approvals,
        "read_file did NOT go through the approval prompt (auto-allowed)",
    )
    check(
        stream_calls["count"] >= 2,
        f"a SECOND model turn was requested (stream calls: {stream_calls['count']})",
    )
    round2_messages = (stream_calls["messages"] or [[]])[1] if stream_calls["count"] >= 2 else []
    tool_results_in_round2 = [
        m.get("content")
        for m in round2_messages
        if m.get("role") == "tool"
    ]
    check(
        any("smoke seed content 42" in str(c) for c in tool_results_in_round2),
        f"the read result was submitted to the model in round 2 "
        f"(tool messages: {tool_results_in_round2!r})",
    )
    text2 = _last_text(events2)
    check("SMOKE_READ_DONE" in text2, f"final answer confirms the read: {text2!r}")

    # ──────────────────────────────────────────────────────────────────────────
    # Step 3: Approval-gated write tool — genuine approval step + result round trip
    # ──────────────────────────────────────────────────────────────────────────
    step(3, "Approval-gated write (write_file) — real approval + tool result")
    approval_requests.clear()
    stream_calls["count"] = 0
    stream_calls["messages"] = []
    engine3 = build_engine(
        agent=cowork_agent(),
        workspace=SANDBOX,
        model=MODEL,
        mode=Mode.INTERACTIVE,
        provider=provider,
        approver=_approve_only_write,
        max_iterations=6,
    )
    events3 = asyncio.run(
        _run_turn(
            engine3,
            'Write a file named hello.txt with the content "world" in the workspace '
            "using the write_file tool. After the write succeeds, reply with the "
            "exact text: SMOKE_WRITE_DONE",
        )
    )
    s3 = _summary(events3)
    check(not s3["errors"], f"no engine errors (got {redact(s3['errors'])})")
    write_permission = [
        r for r in approval_requests if r["tool_name"] == "write_file"
    ]
    check(
        bool(write_permission),
        "the permission engine asked for approval of write_file (approver was invoked)",
    )
    check(
        bool([n for n, _r in s3["permission_required"] if n == "write_file"]),
        "a permission_required event was emitted for write_file",
    )
    # Round-4 strengthening: the approver must have seen the EXACT Step-3 write
    # (hello.txt with content "world") — an approval of anything else would not
    # prove the boundary. Note the approver itself only approves that exact
    # write; this check confirms the request it received matched.
    expected_write = [
        r
        for r in write_permission
        if Path(str(r["arguments"].get("path", ""))).name == "hello.txt"
        and r["arguments"].get("content") == "world"
    ]
    check(
        bool(expected_write),
        "the approval request targeted hello.txt with content 'world' "
        f"(approval requests: {write_permission!r})",
    )
    check(
        (SANDBOX / "hello.txt").exists()
        and (SANDBOX / "hello.txt").read_text(encoding="utf-8") == "world",
        "write_file executed in the sandbox and hello.txt contains 'world'",
    )
    check(
        bool([(n, st) for n, st in s3["tool_finished"] if n == "write_file"]),
        f"write_file finished (events: {s3['tool_finished']})",
    )
    check(
        stream_calls["count"] >= 2,
        f"a SECOND model turn was requested after the tool result "
        f"(stream calls: {stream_calls['count']})",
    )
    round2_messages = (stream_calls["messages"] or [[]])[1] if stream_calls["count"] >= 2 else []
    tool_results_in_round2 = [
        m.get("content")
        for m in round2_messages
        if m.get("role") == "tool"
    ]
    check(
        any("hello.txt" in str(c) for c in tool_results_in_round2),
        f"the write result was submitted to the model in round 2 "
        f"(tool messages: {tool_results_in_round2!r})",
    )
    text3 = _last_text(events3)
    check("SMOKE_WRITE_DONE" in text3, f"final answer confirms the write: {text3!r}")

    # ──────────────────────────────────────────────────────────────────────────
    # Step 4: Real refresh path (codex_auth.refresh via access_token)
    # ──────────────────────────────────────────────────────────────────────────
    step(4, "Refresh path — real codex_auth refresh (manual-only without a refresh token)")
    if DRY_RUN:
        print(
            "  ~ Skipped: dry-run has no real credentials. The refresh path is a real "
            "refresh-token POST to the token endpoint and cannot be dry-run — it is "
            "covered by unit tests (test_codex_provider.py).",
            file=sys.stderr,
        )
        check(True, "refresh step skipped in dry-run (documented manual/live-only)")
    elif not refresh_token:
        print(
            "  ~ Skipped: no CODEX_REFRESH_TOKEN. To exercise the real refresh path\n"
            "    manually, run a PKCE login through the app (Settings → Models → Codex)\n"
            "    so a refresh_token is stored, or export CODEX_REFRESH_TOKEN=<...> and\n"
            "    re-run this script. The refresh path is NOT simulated here.",
            file=sys.stderr,
        )
        check(True, "refresh step skipped (documented manual-only)")
    else:
        # Force the stored expiry to 0 (the real clear_token path the provider uses
        # after a 401) and resolve again — access_token() then performs the REAL
        # refresh-token POST to the token endpoint.
        clear_token(secrets)
        refreshed = access_token(secrets)
        check(
            refreshed is not None,
            "access_token() returned a token after forcing expiry (real refresh POST ran)",
        )
        st = status(secrets)
        check(
            st.get("status") in ("signed_in", "expired"),
            f"profile status after refresh: {st.get('status')}",
        )

    # ──────────────────────────────────────────────────────────────────────────
    # Summary
    # ──────────────────────────────────────────────────────────────────────────
    print(file=sys.stderr)
    print(f"{'='*50}", file=sys.stderr)
    print(f"  Passed: {ok} / Failed: {fail} / Total: {ok + fail}", file=sys.stderr)
    print(f"{'='*50}", file=sys.stderr)


# ── Run + cleanup (try/finally: every exit path removes the token-bearing state) ──
try:
    main()
finally:
    _cleanup()

if STATE_DIR.exists():
    print("✗ temp state dir was NOT removed after the run", file=sys.stderr)
    sys.exit(1)

sys.exit(0 if fail == 0 else 1)
