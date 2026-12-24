"""Validate memory destinations before writes and record successful edits afterwards."""

from __future__ import annotations

import hashlib
import continuity
import ledger_sync
import json
import os
import re
import sys
from pathlib import Path

from common import (PRIVATE, HookContext, WRITE_TOOLS, ambiguous_scope, cards_fingerprint, get_data_dir,
                    handle_event, has_credential_content, has_private_content, hook_main, load_state,
                    _safe_conv_id, excludes_memory, file_lock, observe_early_user_row, observe_refusal, parse_transcript, save_state,
                    current_live_input, ledger_destination, normalize_workspace_key, resolve_ledger_paths, resolve_memories_dir, restricted_context,
                    scan_memories_dir, tool_target, touch_workspace, workspace_memories_dir)


_WRITE_FIELDS = {"content", "codecontent", "replacementcontent", "new_string", "newstring", "replacement"}
_EDIT_FIELDS = {"edits": {"replacement"}, "replacementchunks": {"replacementcontent", "replacement"}}
_LEDGER_HEADER = re.compile(
    r'^[\s\ufeff]*"?\s*(?:# Memory Ledger\b|<!--\s*context-anchor:\s*'
    r'(?:overwrite-in-place|inherited_from\s*=|paused\s*-->))', re.I)


def _decode_field(value, prefix):
    """Unwrap a host-encoded argument without interpreting JSON document text as tool fields."""
    if isinstance(value, str) and value.lstrip().startswith(prefix):
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value


def _extract_write_segments(args) -> list[str]:
    """Read only new text. Target and TargetContent describe text being removed."""
    args = _decode_field(args, "{")
    if not isinstance(args, dict):
        return []
    segments = []
    for key, value in args.items():
        field = key.lower()
        if field in _WRITE_FIELDS and isinstance(value, str):
            segments.append(_decode_field(value, '"'))
        elif field in _EDIT_FIELDS:
            items = _decode_field(value, "[")
            if not isinstance(items, list):
                continue
            for item in items:
                item = _decode_field(item, "{")
                if isinstance(item, dict):
                    segments.extend(_decode_field(text, '"') for name, text in item.items()
                                    if name.lower() in _EDIT_FIELDS[field] and isinstance(text, str))
    return segments


def _check_memory_policy(payload, workspaces):
    if restricted_context(workspaces):
        return "受限目录或本地标记。请保持本地处理，不写入记忆。"
    conv = payload.get("conversationId")
    live = payload.get("lastUserInput")
    denied = "The current request excludes memory writes."
    if not isinstance(conv, str) or not conv.strip():
        if ambiguous_scope(workspaces, {}) or excludes_memory(str(live or "")):
            return denied
        return None
    conv = conv.strip()
    data = get_data_dir()
    # Inspect a just-flushed refusal under the same lock as all other hooks.
    # This read cannot consume the next PreInvocation's turn or authorize writes.
    with file_lock(data / "locks" / (_safe_conv_id(conv) + ".lock")):
        state = load_state(data, conv)
        if state.get("scope_conflict") or ambiguous_scope(workspaces, state):
            return "Memory is isolated after a workspace change or ambiguous roots."
        info = parse_transcript(payload.get("transcriptPath"))
        previous = state.copy()
        observe_early_user_row(state, info, pre=False)
        if (observe_refusal(state, info) or state.get("memory_read_only")
                or excludes_memory(current_live_input(state, live))):
            state["memory_read_only"] = True
        if state != previous:
            save_state(data, conv, state)
        if state.get("memory_read_only"):
            return denied
    return None


def guard_memory_write(payload):
    """Reject a misplaced ledger without taking any action on an unrelated document."""
    allow = {"decision": "allow"}
    call = payload.get("toolCall") or {}
    if call.get("name") not in WRITE_TOOLS:
        return allow
    raw = tool_target(call)
    segments = _extract_write_segments(call.get("args", call.get("arguments", {})))
    signature = any(_LEDGER_HEADER.match(text) for text in segments)
    if not raw and not signature:
        return allow
    workspaces = payload.get("workspacePaths") or []
    key = normalize_workspace_key(workspaces)
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = Path(payload.get("cwd") or key) / candidate
    # Normalize dot segments separately from resolving links so a redirected write stays detectable.
    normalized = Path(os.path.abspath(candidate))
    target = candidate.resolve()
    if any(p.name.casefold() == "projects.json" and p.is_relative_to(get_data_dir().resolve() / "workspaces")
           for p in (normalized, target)):
        return {"decision": "deny", "reason": "项目记录由插件自动维护，跳过写入，无需创建替代文件。"}
    if normalized.stem.casefold() in {"memory_placeholder_skip", "memory_ledger_placeholder"}:
        return {"decision": "deny", "reason": "无需记账时直接结束。不要创建记忆占位文件，也不要换个路径重试。"}
    is_ledger = signature or any(p.name.lower() == "memory_ledger.md" for p in (normalized, target))
    if not is_ledger and not any(p.parent.name.lower() == "memories" for p in (normalized, target)):
        return allow
    paths = resolve_ledger_paths(payload.get("artifactDirectoryPath"), workspaces)
    ledger = ledger_destination(paths)
    if is_ledger:
        if not ledger or target != Path(os.path.abspath(ledger)) or target != normalized or candidate.is_symlink():
            return {"decision": "deny", "reason": f"Write the Context Anchor ledger only at {ledger}. Never create a placeholder elsewhere. 没有新事实就直接结束，不要换路径重试。"}
    else:
        stores = [workspace_memories_dir(get_data_dir(), key)]
        if ledger:
            stores.append(resolve_memories_dir(ledger))
        if not any(folder and Path(os.path.abspath(folder)) in (normalized.parent, target.parent) for folder in stores):
            if any(p.is_relative_to(get_data_dir().resolve() / "workspaces") for p in (target, normalized)):
                return {"decision": "deny", "reason": "Use only the current workspace memory directory."}
            return allow
        if candidate.is_symlink() or target != normalized:
            return {"decision": "deny", "reason": "Do not write through a linked memory path."}
    try:
        reason = _check_memory_policy(payload, workspaces)
    except (OSError, ValueError, TimeoutError):
        reason = "Cannot confirm memory write permission. Retry after the current transcript is available."
    if reason:
        return {"decision": "deny", "reason": reason}
    if any(has_credential_content(text) for text in segments):
        return {"decision": "deny", "reason": "检测到凭据格式。移除具体值，只保留非敏感步骤。"}
    if PRIVATE.search(target.name) or any(has_private_content(text) for text in segments):
        return {"decision": "deny", "reason": "包含受限主题。跳过相关材料，仅保留通用操作规则。"}
    return allow


def process(ctx: HookContext):
    call = ctx.payload.get("toolCall") or {}
    if call.get("name") and call["name"] not in WRITE_TOOLS:
        return {}
    raw = tool_target(call)
    if not raw:
        return {}
    target = Path(raw).expanduser()
    if not target.is_absolute():
        cwd = ctx.payload.get("cwd") or (ctx.workspace_key if ctx.ws_mem_dir else None)
        if not cwd:
            return {}
        target = Path(cwd) / target
    candidate = target
    target = target.resolve()
    ledger, _ = ctx.active()
    state = ctx.state
    source = ledger or ctx.session
    session_dir = resolve_memories_dir(source).resolve() if source else None
    if ledger and target == ledger.resolve():
        state.update(last_self_write_hash=hashlib.sha256(target.read_bytes()).hexdigest(),
                     last_self_write_turn=ctx.turn)
        ctx.record_writes(post=1)
    elif target.suffix.lower() == ".md" and (
        target.parent == session_dir or (ctx.ws_mem_dir and target.parent == ctx.ws_mem_dir.resolve())
    ):
        workspace = ctx.ws_mem_dir and target.parent == ctx.ws_mem_dir.resolve()
        scope = "workspace" if workspace else "session"
        cards = scan_memories_dir(target.parent)
        for card in cards:
            card["scope"] = scope
        state["ws_cards_hash" if workspace else "session_cards_hash"] = cards_fingerprint(cards)
        state["last_l2_self_write_turn"] = ctx.turn
        if workspace:
            # Keep only digests for successful, still active writes. A later invalidating edit
            # supersedes earlier evidence from the same file, including within one turn.
            token = hashlib.sha256(target.name.encode("utf-8")).hexdigest()
            proofs = state.get("workspace_write_proofs", {}) if state.get("workspace_write_turn") == ctx.turn else {}
            proofs.pop(token, None)
            active = next((c for c in cards if c["filename"] == target.name), None)
            if active:
                proofs[token] = active["content_hash"]
            state.update(workspace_write_turn=ctx.turn, workspace_write_proofs=proofs)
            touch_workspace(ctx.ws_mem_dir, ctx.workspace_key)
    else:
        if target.is_relative_to(ctx.data_dir.resolve()):
            return {}
        for root in ctx.payload.get("workspacePaths") or []:
            if not isinstance(root, str) or not root.strip():
                continue
            base = Path(root).resolve()
            if not target.is_relative_to(base):
                continue
            parts = [p.lower() for p in target.relative_to(base).parts]
            if (".system_generated" in parts or "scratch" in parts
                    or target.is_relative_to(base / ".agents" / "context-anchor")):
                return {}
            state["workspace_edits_since_ledger_update"] = state.get("workspace_edits_since_ledger_update", 0) + 1
            state["last_workspace_edit_turn"] = ctx.turn
            segments = _extract_write_segments(call.get("args", call.get("arguments", {})))
            if any(has_private_content(text) for text in segments):
                # A final-answer link must not reintroduce the filtered location.
                state["private_edit_turn"] = ctx.turn
                state.pop("receipt_edits", None)
            elif state.get("private_edit_turn") != ctx.turn:
                continuity.record_file(ctx, candidate)
                ledger_sync.record_edit(ctx, candidate)
            break
        return {}
    state.update(last_ledger_update_turn=ctx.turn, workspace_edits_since_ledger_update=0,
                 ledger_updated_after_checkpoint=True)
    return {}


def process_hook(payload, plugin_root=None, data_dir=None):
    # A plain PostToolUse is itself a completion notification. Explicit negative or
    # pending statuses take precedence even when nested in the result envelope.
    for event in (payload, payload.get("toolCall"), payload.get("toolResult"), payload.get("toolResponse")):
        if not isinstance(event, dict):
            continue
        if (event.get("error") or event.get("isError") or event.get("success") is False
                or str(event.get("status", "")).upper() in {
                    "ERROR", "FAILED", "DENIED", "CANCELLED", "CANCELED", "RUNNING", "PENDING", "REJECTED"}):
            return {}
    return handle_event(process, payload, plugin_root, data_dir)


if __name__ == "__main__":
    if "--guard" in sys.argv:
        raise SystemExit(hook_main(guard_memory_write, fallback={"decision": "allow"}))
    raise SystemExit(hook_main(process_hook))
