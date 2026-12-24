"""Record verified deliveries silently, without requesting a follow-up reply."""

from __future__ import annotations

import continuity
import ledger_sync
from common import (HookContext, excludes_memory, handle_event, has_private_content, hook_main,
                    is_paused, restricted_workspace, sha256_text)
from recall import EXACT_REPLY


def process(ctx: HookContext):
    state, info = ctx.state, ctx.transcript
    if (ctx.forked or state.get("memory_read_only") or state.get("suppress_stop_turn") == ctx.turn
            or state.get("private_edit_turn") == ctx.turn):
        return {}
    if state.get("pending_turns") or info["user_turns"] < state.get("transcript_high", 0):
        return {}

    # Stop may replay the previous request. Only accept the turn identified by PreInvocation.
    identity = state.get("live_prompt_hash")
    live = str(ctx.payload.get("lastUserInput") or "").strip()
    latest = (info["recent_user_inputs"] or [""])[-1].strip()
    prompt = live if live and sha256_text(live) == identity else latest
    if not prompt or sha256_text(prompt) != identity:
        return {}
    if excludes_memory(prompt) or EXACT_REPLY.search(prompt) or has_private_content(prompt):
        return {}
    ledger, _ = ctx.active()
    if restricted_workspace(ctx.workspace_key) or (ledger and is_paused(ledger.read_text(encoding="utf-8-sig"))):
        return {}
    linked = continuity.record_delivery(ctx, prompt)
    try:
        ledger_sync.finish(ctx, prompt, linked)
    except (OSError, RuntimeError, ValueError):
        # A busy or changed ledger must not lose project tracking or delay the answer.
        pass
    return {}


def process_hook(payload, plugin_root=None, data_dir=None):
    if (payload.get("terminationReason") not in ("NO_TOOL_CALL", "model_stop")
            or payload.get("fullyIdle") is not True or payload.get("continuationActive") is True
            or int(payload.get("executionNum") or 0) > 1):
        return {}
    # Keep the legacy switch for installations that opted out of Stop processing.
    return handle_event(process, payload, plugin_root, data_dir, enabled_by="enable_stop_review")


if __name__ == "__main__":
    raise SystemExit(hook_main(process_hook))
