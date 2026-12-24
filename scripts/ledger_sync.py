"""Bounded, evidence-only receipts at Stop and an optional next-turn review."""

from __future__ import annotations

import os
import re

import continuity
from common import (DEFAULT_LEDGER_TEMPLATE, L2_INDEX_START, atomic_write_text, file_lock,
                    has_private_content, is_paused, measure_ledger_metrics, parse_memory_card,
                    register_ledger, restricted_workspace, sha256_text)
from recall import CONTINUE, CORRECTION, EXACT_REPLY, NO_RESUME, managed_card, memory_requests

_LIMIT = 6
_SECTION = "## 6. Active Files & Next"
_START = "<!-- context-anchor: receipts "
_END = "<!-- context-anchor: /receipts -->"
_BLOCK = re.compile(r"(?m)^" + re.escape(_START) + r"([0-9a-f]{64}) -->\r?\n"
                    r"((?:- [^\r\n]{1,250}\r?\n){1,6})" + re.escape(_END) + r"\r?\n")
_DECISION = re.compile(r"取舍|最终方案|决定采用|确认采用|技术结论|选型依据|不再采用|放弃方案|"
                       r"\b(?:trade-?offs?|decided to|design decision|rejected because)\b", re.I)


def _split(text):
    """The checksum protects edits inside the managed block, including hand-written lines."""
    block = _BLOCK.search(text)
    if not block:
        return (text, []) if _START not in text and _END not in text else (None, [])
    if (text.count(_START) != 1 or text.count(_END) != 1
            or sha256_text(block[2]) != block[1]):
        return None, []
    return text[:block.start()] + text[block.end():], block[2].splitlines()


def _target(ctx, ledger):
    path = ledger or ctx.session
    if not path or path.resolve() != path or path.is_symlink() or restricted_workspace(str(path.parent)):
        return None
    if ledger:
        if path.stat().st_nlink != 1:
            return None
    elif (not ctx.config["auto_start"] or os.path.lexists(path) or not path.parent.is_dir()
          or any(path.is_relative_to(root) for root in continuity._roots(ctx))):
        return None
    return path


def begin(ctx, prompt, ledger, raw, *, blocked):
    """Bind successful tool receipts to the exact input, destination and original manual text."""
    state = ctx.state
    state.pop("receipt_source", None)
    state.pop("receipt_edits", None)
    if (blocked or ctx.forked or not ctx.config["enable_stop_review"] or not ctx.ws_mem_dir
            or EXACT_REPLY.search(prompt) or state.get("suppress_stop_turn") == ctx.turn):
        return
    try:
        path = _target(ctx, ledger)
    except (OSError, RuntimeError, ValueError):
        return
    if not path or (ledger and not raw):
        return
    base, old = _split(raw.decode("utf8"))
    if base is None:
        return
    state.update(receipt_turn=ctx.turn, receipt_source={
        "target": sha256_text(str(path)), "prompt": sha256_text(prompt.strip()),
        "base": sha256_text(base), "had_block": bool(old),
    })


def _current(ctx):
    state = ctx.state
    source = state.get("receipt_source")
    return (source and ctx.config["enable_stop_review"] and state.get("receipt_turn") == ctx.turn
            and source["prompt"] == state.get("live_prompt_hash") and not state.get("memory_read_only")
            and not ctx.forked and not state.get("pending_turns") and not ctx.transcript.get("awaiting_request"))


def adopt_template(ctx, ledger, raw):
    """Adaptive mode can initialize a ledger between two tools on the same turn."""
    if _current(ctx) and ledger and raw == DEFAULT_LEDGER_TEMPLATE.encode("utf8"):
        source = ctx.state["receipt_source"]
        if source["target"] == sha256_text(str(ledger)) and source["base"] == sha256_text(""):
            source["base"] = sha256_text(DEFAULT_LEDGER_TEMPLATE)


def _location(ctx, path):
    try:
        location = continuity._inside(ctx, path)
        if (location and re.fullmatch(r"[\w ./()+（）、\-]{1,180}", location[1])
                and path.stat().st_nlink == 1):
            return list(location)
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def record_edit(ctx, candidate):
    if not _current(ctx):
        return
    location = _location(ctx, candidate)
    if location:
        edits = ctx.state.get("receipt_edits", [])
        ctx.state["receipt_edits"] = [location] + [e for e in edits if e != location][:_LIMIT-1]


def _progress(ctx, prompt):
    # Refer to the active card. Never copy a value that could later be corrected or revoked.
    if ctx.state.get("saved_preference_turn") != ctx.turn:
        return None
    for action, title, value in memory_requests(prompt):
        if action != "progress":
            continue
        name = "progress-" + sha256_text(title.casefold())[:16] + ".md"
        path = ctx.ws_mem_dir / name
        if not path.is_file() or path.resolve() != path or path.stat().st_size > 262144:
            continue
        card = parse_memory_card(path)
        if (not card["inactive"] and not card["sensitive"]
                and card["content_hash"] == sha256_text(managed_card(title, value, True, card["updated"]))):
            return "- 用户确认进度（仅以有效工作区卡片为准） " + name
    return None


def _receipts(ctx, prompt, linked, edits):
    roots = continuity._roots(ctx)
    rows = []
    progress = _progress(ctx, prompt)
    if progress:
        rows.append(progress)
    seen = set()
    for kind, files in (("回复引用的文件（仅核实存在）", linked),
                        ("工具写入", [roots[i] / name for i, name in edits if 0 <= i < len(roots)])):
        for path in files:
            location = _location(ctx, path)
            if not location or path in seen:
                continue
            seen.add(path)
            index, name = location
            prefix = f"工作区 {index+1}/" if len(roots) > 1 else ""
            rows.append(f"- {kind} `{prefix}{name}`")
    return rows[:_LIMIT]


def _merge(ctx, original, source, rows):
    base, old = _split(original)
    if (base is None or (source["had_block"] and not old) or sha256_text(base) != source["base"]
            or is_paused(original) or has_private_content(original)):
        return None
    base = base or DEFAULT_LEDGER_TEMPLATE
    newline = "\r\n" if "\r\n" in base else "\n"
    header = _SECTION + newline
    if base.count(header) != 1 or newline + header not in base.split(L2_INDEX_START)[0]:
        return None
    pos = base.index(header) + len(header)
    # Retain other conversations' receipts under the same lock. Never truncate manual notes.
    unique = {}
    for row in rows + old:
        # A file may have been linked in one turn and edited again in another.
        unique.setdefault(os.path.normcase(row.partition("`")[2] or row), row)
    combined = list(unique.values())[:_LIMIT]
    while len(combined) >= len(rows):
        body = newline.join(combined) + newline
        block = _START + sha256_text(body) + " -->" + newline + body + _END + newline
        text = base[:pos] + block + base[pos:]
        if all(size <= ctx.config["max_" + key] for key, size in measure_ledger_metrics(text).items()):
            return text
        combined.pop()
    return None


def finish(ctx, prompt, linked):
    state, info = ctx.state, ctx.transcript
    if not _current(ctx) or state.get("receipt_done_turn") == ctx.turn:
        return
    edits = state.pop("receipt_edits", [])
    response = info.get("delivery", "")
    latest = (info["recent_user_inputs"] or [""])[-1].strip()
    if (not info.get("last_user_explicit") or latest != prompt or has_private_content(response)
            or info["current_turn_has_ledger_write"] or state.get("last_self_write_turn") == ctx.turn):
        return
    source = state["receipt_source"]
    rows = _receipts(ctx, prompt, linked, edits)
    review = (state.get("saved_preference_turn") != ctx.turn and (
        len(edits) >= 2 or info["current_turn_checkpoint"] or CORRECTION.search(prompt)
        or _DECISION.search(prompt) or _DECISION.search(response)))
    if not rows and not review:
        return
    # Match the pin/unpin lock. Conversation locks alone cannot serialize a project ledger.
    lock = ctx.data_dir / "locks" / ("pin-" + sha256_text(ctx.workspace_key) + ".lock")
    with file_lock(lock, timeout=0.25):
        ledger, _ = ctx.active()
        path = _target(ctx, ledger)
        if (not path or sha256_text(str(path)) != source["target"]
                or (ledger and source["base"] == sha256_text(""))):
            return
        raw = path.read_bytes() if ledger else b""
        original = raw.decode("utf8")
        text = original
        if rows:
            text = _merge(ctx, original, source, rows)
            if text is None:
                return
            if text != original:
                atomic_write_text(path, text, expected=raw if ledger else None, create_only=not ledger)
                state["receipt_hash"] = sha256_text(text)
                register_ledger(ctx, path, True)
        else:
            base, _ = _split(original)
            if base is None or sha256_text(base) != source["base"]:
                return
        state["receipt_done_turn"] = ctx.turn
        if review:
            state.update(pending_ledger_turn=ctx.turn, pending_ledger={
                "target": source["target"], "project": state.get("project_key"),
                "digest": sha256_text(text),
            })


def needs_followup(ctx, prompt, raw, no_history):
    """Spend at most one hint on the next genuine, related request. Never schedule a model call."""
    state = ctx.state
    turn = state.get("pending_ledger_turn", 0)
    if turn >= ctx.turn or "pending_ledger" not in state:
        return False
    pending = state.pop("pending_ledger")
    state.pop("pending_ledger_turn", None)
    source = state.get("receipt_source")
    return bool(turn + 1 == ctx.turn and source and not no_history and not NO_RESUME.search(prompt)
                and not state.get("memory_read_only") and not memory_requests(prompt)
                and (not ctx.config["project_continuity"] or continuity.tracking(ctx))
                and source["target"] == pending["target"] and pending["project"] == state.get("project_key")
                and pending["digest"] == sha256_text(raw.decode("utf8"))
                and (CONTINUE.search(prompt) or CORRECTION.search(prompt) or _DECISION.search(prompt)))
