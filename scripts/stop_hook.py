"""Request at most one memory review per active user turn."""

from __future__ import annotations

from common import PRIVATE, HookContext, handle_event, hook_main, is_paused, is_template_only, restricted_workspace
from recall import CORRECTION, EXACT_REPLY, READ_ONLY


def process(ctx: HookContext):
    state, info = ctx.state, ctx.transcript
    prompt = str(ctx.payload.get("lastUserInput") or (info["recent_user_inputs"] or [""])[-1])
    if READ_ONLY.search(prompt) or EXACT_REPLY.search(prompt) or PRIVATE.search(prompt):
        return {}
    ledger, _ = ctx.active()
    last_update = int(state.get("last_ledger_update_turn") or 0)
    branch_edits = any(state.get(key) for key in ("last_workspace_edit_turn", "last_self_write_turn",
                                                   "last_l2_self_write_turn"))
    if (ledger is None or (ctx.forked and not branch_edits)
            or state.get("saved_preference_turn") == ctx.turn
            or int(state.get("last_stop_review_turn") or 0) >= ctx.turn
            or last_update >= ctx.turn or info["current_turn_has_ledger_write"]):
        return {}
    text = ledger.read_text(encoding="utf-8-sig")
    if is_paused(text) or restricted_workspace(ctx.workspace_key):
        return {}
    edits = int(state.get("workspace_edits_since_ledger_update") or 0)
    interval = int(ctx.config["checkpoint_review_every_turns"])
    unsynced = info["current_turn_checkpoint"] or (
        info["checkpoint_count"] > 0 and state.get("ledger_updated_after_checkpoint") is False
    )
    periodic = ctx.turn - last_update >= interval and (edits or info["current_turn_tool_calls"] >= 2)
    correction = bool(CORRECTION.search(prompt)) and not PRIVATE.search(prompt)
    text_review = (interval > 0 and ctx.turn % interval == 0 and not info["current_turn_tool_calls"]
                   and last_update < ctx.turn and not PRIVATE.search(prompt))
    if correction or text_review or unsynced or periodic or edits >= 2 or (edits and is_template_only(text)):
        state["last_stop_review_turn"] = ctx.turn
        return {"decision": "continue", "reason":
                "Review task progress, confirmed conclusions, constraints and durable workspace rules. "
                "检查纯文本中的更正与新决策，原地更新 memory_ledger.md。可跨会话复用的非保密偏好和已确认的非保密项目进度"
                f"写入 {ctx.ws_mem_dir or 'session memories/'} 下同名卡片（含适用条件和原因），"
                "进度只写任务、核实依据和下一步，完成后标记 status: completed。"
                "无新增事实就跳过。勿重发上一份答复，勿将稿件、敏感原话或凭据存入记忆。"}
    return {}


def process_hook(payload, plugin_root=None, data_dir=None):
    if (payload.get("terminationReason") not in ("NO_TOOL_CALL", "model_stop")
            or payload.get("fullyIdle") is not True or payload.get("continuationActive") is True
            or int(payload.get("executionNum") or 0) > 1):
        return {}
    return handle_event(process, payload, plugin_root, data_dir, enabled_by="enable_stop_review")


if __name__ == "__main__":
    raise SystemExit(hook_main(process_hook))
