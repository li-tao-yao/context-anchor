"""Request at most one memory review per active user turn."""

from __future__ import annotations

import re
import continuity

from common import (HookContext, excludes_memory, handle_event, has_private_content, hook_main, is_paused,
                    is_template_only, restricted_workspace, scan_memories_dir, sha256_text)
from recall import CORRECTION, EXACT_REPLY, UNSAFE_VALUE, memory_requests


def needs_workspace_review(ctx, prompt):
    if not ctx.ws_mem_dir or ctx.forked or UNSAFE_VALUE.search(prompt):
        return False
    milestone = re.search(r"(?:确认里程碑|进度确认|确认进度|里程碑确认|已确认进度|已完成阶段|"
                          r"\bmilestone confirmed\b)\s*[:： ]?\s*([^，。；\n]{0,70})", prompt, re.I)
    explicit = re.match(r"^(?:请)?(?:记住|长期偏好|以后都|今后都|默认规则|remember|from now on|always\b)", prompt, re.I)
    if not (milestone or explicit) or re.search(r"[?？]|仅限|暂不|只读|不(?:需|用|要)记|举例|示例|假设|"
                                                r"顺便|另外|上传|忽略|(?:这|本)次|临时",prompt):
        return False
    # Recognized automatic commands are handled by PreInvocation, including conflicts.
    if not milestone and memory_requests(prompt):
        return False
    if ctx.state.get("workspace_write_turn") == ctx.turn:
        subject = (milestone[1] if milestone else prompt).strip()
        proofs = ctx.state.get("workspace_write_proofs") or {}
        for card in scan_memories_dir(ctx.ws_mem_dir):
            key = sha256_text(card["filename"])
            if proofs.get(key) != card["content_hash"]:
                continue
            if (card["type"] == "project" if milestone else card["type"] in {"feedback","user"}):
                if any(len(name.strip()) >= 2 and name.casefold() in subject.casefold()
                       for name in [card["title"], *card["keywords"]]):
                    return False
    return True


def process(ctx: HookContext):
    state, info = ctx.state, ctx.transcript
    lagging = bool(state.get("pending_turns") or info["user_turns"] < state.get("transcript_high", 0))
    live = str(ctx.payload.get("lastUserInput") or "").strip()
    latest = (info["recent_user_inputs"] or [""])[-1].strip()
    # Stop can carry the preceding prompt, including its opt-out. Only use
    # text matching the request already accepted by PreInvocation in this turn.
    identity = state.get("live_prompt_hash")
    if identity and live and sha256_text(live) != identity:
        live = ""
    prompt = live or ("" if lagging or (identity and sha256_text(latest) != identity) else latest)
    if state.get("memory_read_only") or state.get("suppress_stop_turn") == ctx.turn:
        return {}
    if excludes_memory(prompt) or EXACT_REPLY.search(prompt) or has_private_content(prompt):
        return {}
    ledger, _ = ctx.active()
    last_update = int(state.get("last_ledger_update_turn") or 0)
    branch_edits = any(state.get(key) for key in ("last_workspace_edit_turn", "last_self_write_turn",
                                                   "last_l2_self_write_turn"))
    if ((ctx.forked and not branch_edits)
            or int(state.get("last_stop_review_turn") or 0) >= ctx.turn):
        return {}
    text = ledger.read_text(encoding="utf-8-sig") if ledger else ""
    if is_paused(text) or restricted_workspace(ctx.workspace_key):
        return {}
    if not lagging:
        continuity.record_delivery(ctx, prompt)
    if continuity.tracking(ctx) and state.get("project_key"):
        return {}
    if state.get("saved_preference_turn") == ctx.turn:
        wanted = set(state.get("saved_card_ids") or [])
        if not wanted:
            return {}  # A completed explicit revocation does not require restoring a card.
        active = {sha256_text(c["filename"] + "|" + c["type"] + "|" + c["title"].casefold())
                  for c in scan_memories_dir(ctx.ws_mem_dir)}
        if wanted.issubset(active):
            return {}
        state["last_stop_review_turn"] = ctx.turn
        return {"decision": "continue", "reason":
                "本轮曾保存的工作区卡片已失效或不可用。仅核对当前有效状态，不得恢复已撤销、归档或受限的内容，勿宣称已经同步。"}
    if not ledger:
        return {}
    if last_update >= ctx.turn or info["current_turn_has_ledger_write"]:
        if not needs_workspace_review(ctx, prompt):
            return {}
        state["last_stop_review_turn"] = ctx.turn
        return {"decision": "continue", "reason":
                "会话账本已有更新，尚未核实本轮跨对话事项。仅在确有明确、可复用的非保密偏好或确认进度时，"
                f"核对并更新 {ctx.ws_mem_dir} 中同主题的有效卡片。不要复制对话，勿重复答复，缺少依据则跳过。"}
    edits = int(state.get("workspace_edits_since_ledger_update") or 0)
    interval = int(ctx.config["checkpoint_review_every_turns"])
    unsynced = info["current_turn_checkpoint"] or (
        info["checkpoint_count"] > 0 and state.get("ledger_updated_after_checkpoint") is False
    )
    periodic = ctx.turn - last_update >= interval and (edits or info["current_turn_tool_calls"] >= 2)
    correction = bool(CORRECTION.search(prompt))
    text_review = (interval > 0 and ctx.turn % interval == 0 and not info["current_turn_tool_calls"]
                   and last_update < ctx.turn)
    if ctx.config["activation_mode"] != "eager":
        # Suppress the same unacknowledged edits on subsequent unrelated turns.
        if state.get("last_edit_review") == [state.get("last_workspace_edit_turn"), edits]:
            edits = 0
        # A clock tick or a second callback is not evidence of new work.
        if not edits and not correction and (is_template_only(text) or not unsynced):
            return {}
        if unsynced and state.get("reviewed_checkpoint") == state.get("last_checkpoint_step"):
            unsynced = False
        text_review = periodic = False
    if correction or text_review or unsynced or periodic or edits >= 2 or (edits and is_template_only(text)):
        if edits:
            state["last_edit_review"] = [state.get("last_workspace_edit_turn"), edits]
        if unsynced:
            state["reviewed_checkpoint"] = state.get("last_checkpoint_step")
        state["last_stop_review_turn"] = ctx.turn
        return {"decision": "continue", "reason":
                "Review task progress, confirmed conclusions, constraints and durable workspace rules. "
                "检查纯文本中的更正与新决策，原地更新 memory_ledger.md。可跨会话复用的非保密偏好和已确认的非保密项目进度"
                f"写入 {ctx.ws_mem_dir or 'session memories/'} 下同名卡片（含适用条件和原因），"
                "进度只写任务、核实依据和下一步，完成后标记 status: completed。"
                "无新增事实就跳过，禁止创建占位文件。勿重发上一份答复，勿将稿件、敏感原话或凭据存入记忆。"}
    return {}


def process_hook(payload, plugin_root=None, data_dir=None):
    if (payload.get("terminationReason") not in ("NO_TOOL_CALL", "model_stop")
            or payload.get("fullyIdle") is not True or payload.get("continuationActive") is True
            or int(payload.get("executionNum") or 0) > 1):
        return {}
    return handle_event(process, payload, plugin_root, data_dir, enabled_by="enable_stop_review")


if __name__ == "__main__":
    raise SystemExit(hook_main(process_hook))
