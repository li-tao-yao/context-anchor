"""Shared utilities for the Context Anchor Antigravity plugin."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import traceback
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

DEFAULT_CONFIG: dict[str, Any] = {
    "activation_mode": "adaptive",
    "auto_start": True,
    "project_continuity": True,
    "read_engramory": False,
    "skip_subagents": True,
    "auto_detect_after_turns": 4,
    "auto_detect_recheck_turns": 4,
    "reanchor_every_turns": 4,
    "checkpoint_review_every_turns": 4,
    "max_lines": 140,
    "max_chars": 5500,
    "max_bytes": 16384,
    "max_index_chars": 2500,
    "max_injection_chars": 9000,
    "l2_index_max_entries": 30,
    "workspace_index_max_entries": 30,
    "l2_card_max_lines": 200,
    "l2_card_max_chars": 8000,
    "l2_keyword_hints": True,
    "l2_max_hint_matches": 4,
    "enable_stop_review": True,
    "inherit_on_fork": True,
    "fork_max_age_hours": 48,
    "registry_max_entries": 200
}


DEFAULT_LEDGER_TEMPLATE = """<!-- context-anchor: overwrite-in-place -->
# Memory Ledger

## 1. Goal & Scope
- (State the core objective and boundaries of this conversation/task.)

## 2. Hard Constraints
- (Keep red lines in L1. Include a brief Why for non-obvious constraints.)

## 3. Task Progress
- Done (with evidence):
- In Progress:
- Blocked:
- Remaining:

## 4. Current Consensus
- (Record the latest confirmed baseline. Include Why and How to apply for key decisions. Overwrite obsolete values in place.)

## 5. Rejected & Pitfalls
- (List rejected approaches and why.)

## 6. Active Files & Next
- (Key workspace file paths if any, and the immediate next step.)
"""

TEMPLATE_PLACEHOLDER_MARKERS = tuple(
    line[2:] for line in DEFAULT_LEDGER_TEMPLATE.splitlines() if line.startswith("- ")
)
V03_PLACEHOLDERS = (
    "(State the core objective and boundaries of this conversation/task.)",
    "(Non-negotiable requirements, dimensions, tolerances, rules, style, or budget limits. Keep high-risk rules here in L1; never demote them solely to L2.)",
    "(Latest confirmed decisions, active version baseline, or plan. Overwrite obsolete values in place; offload bulky detail tables/glossaries to memories/*.md.)",
    "(Approaches, parameters, or options explicitly rejected and why, so they are not proposed again.)",
    "(Key workspace file paths if any, and the immediate next step.)",
)


LEGACY_TEMPLATE_PLACEHOLDER_MARKERS = (
    "(State the core objective and boundaries of this conversation/task.)",
    "(Non-negotiable requirements, dimensions, tolerances, rules, style, or budget limits.)",
    "(Latest confirmed decisions, specs, or plan. Overwrite obsolete values in place; never keep superseded versions alongside current ones.)",
    "(Approaches, parameters, or options explicitly rejected and why, so they are not proposed again.)",
    "(Key workspace file paths if any, and the immediate next step.)",
)

REQUIRED_SECTION_KEYWORDS = (
    "goal & scope",
    "hard constraints",
    "task progress",
    "current consensus",
    "rejected",
    "next",
)

PAUSED_RE = re.compile(r"<!--\s*context-anchor:\s*paused\s*-->", re.IGNORECASE)
INHERITED_LINE_RE = re.compile(r"^<!--\s*context-anchor:\s*inherited_from=.*?-->\r?\n?", re.MULTILINE)
L2_INDEX_START = "<!-- context-anchor: l2-index:start -->"
L2_INDEX_END = "<!-- context-anchor: l2-index:end -->"
L2_INDEX_BLOCK_RE = re.compile(
    r"\r?\n*<!--\s*context-anchor:\s*l2-index:start\s*-->.*?<!--\s*context-anchor:\s*l2-index:end\s*-->\r?\n*",
    re.DOTALL | re.IGNORECASE,
)
SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9\u4e00-\u9fff_.-]+")
# Exempt complete technical terms only. A credential may itself start with "token-" or "auth.".
_BEARER_VALUE = (r"bearer\s+(?!(?:tokens?(?:-based)?|auth|headers?|schemes?|authentication|authorization|"
                 r"flows?|prefix(?:es)?|formats?)(?=$|[\s,;:!?，。；：！？（()）\[\]【`*]|\.(?:\s|$)))\S+")
_PRIVATE_MARKERS = (r"秘密|保密|confidential|\.env\b|"
                    r"private key|密码|口令|密钥|令牌|私钥|(?<![A-Za-z0-9_])(?:sk-[\w-]{12,}|gh[pousr]_)|"
                    + _BEARER_VALUE)
_CREDENTIAL_ASSIGNMENT = (r"(?:(?<![A-Za-z0-9])|(?-i:(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])))"
                          r"(?:password|passwd|cookie|secret|api[_ -]?key|token)"
                          r"""["'`*_]{0,3}\s*[:=：＝]""")
# Preserve the original directory exclusions even when terms like "Cookie policy" are safe in prose.
RESTRICTED_PATH = re.compile(_PRIVATE_MARKERS + r"|password|passwd|cookie|token\s*[:=]|api[_ -]?key", re.I)
PRIVATE = re.compile(_PRIVATE_MARKERS + "|" + _CREDENTIAL_ASSIGNMENT, re.I)

# Only complete, value-free prohibitions qualify. Never apply these exceptions
# to filenames, workspace paths, arbitrary suffixes or fragments within a line.
_LIST_MARKER = r"(?:[-*+]|\d{1,3}[.)])[ \t]+"
_KEY_TERM = r"(?:private keys?|\x60private keys?\x60)"
_POLICY_LINE = re.compile(
    rf"^(?P<indent>[ \t]*)(?P<bullet>{_LIST_MARKER})?"
    r"(?:(?:不要|禁止|严禁|切勿|请勿|不得|避免|勿)(?:提交|上传|推送|公开|分享|泄露)[ \t]*"
    rf"(?:{_KEY_TERM}|密码|口令|密钥|令牌|私钥|(?:科研|研究|实验|试验|原始|临床)数据|审稿意见)"
    r"|(?:do not|don't|never) (?:commit|push|upload|publish|share|expose) "
    rf"(?:{_KEY_TERM}|(?:research|experimental|clinical) data))"
    r"[。.!！]?[ \t]*(?=\r?$)", re.I | re.M)
_LINE_BREAKS = re.compile(r"(?:\r?\n[ \t]*(?=\r?\n|\Z))*\r?\n?")
_NEXT_BLOCK = re.compile(r"#{1,6}[ \t]+|<!-- context-anchor: l2-index:start -->")
_SIBLING_ITEM = re.compile(rf"(?P<indent>[ \t]*){_LIST_MARKER}(?P<body>[^\r\n]+)", re.M)
# The ledger template asks for a reason alongside each constraint. Allow
# constraint labels, but never arbitrary detail fields or assignments.
_CONSTRAINT_LABEL = re.compile(r"(?:^|[（(])[ \t]*(?:why|目标|规则|约束|原因|要求)[ \t]*[:：]", re.I)
_SIBLING_DETAIL = re.compile(
    r"[:=：＝\\]|(?<![a-z0-9_-])/|~[\w.-]*/|\.\./|(?<![a-z0-9_-])\.[\w.-]", re.I)
_CREDENTIAL = re.compile(_CREDENTIAL_ASSIGNMENT + "|" + _BEARER_VALUE
                         + r"|密码|口令|密钥|令牌|私钥|private key|sk-[\w-]{12,}|gh[pousr]_", re.I)


def _without_policy_lines(text: str) -> str:
    def replace(match):
        # Wrapped text, nested items and assignments can qualify the preceding
        # line even across an empty line. Only independent blocks may follow.
        following = _LINE_BREAKS.match(text, match.end()).end()
        if following == len(text) or _NEXT_BLOCK.match(text, following):
            return ""
        policy = _POLICY_LINE.match(text, following)
        if policy:
            if len(policy["indent"]) > len(match["indent"]) or (match["bullet"] and not policy["bullet"]):
                return match[0]
            return ""
        sibling = _SIBLING_ITEM.match(text, following)
        if not match["bullet"] or not sibling or len(sibling["indent"]) > len(match["indent"]):
            return match[0]
        body = sibling["body"]
        if PRIVATE.search(body) or _SIBLING_DETAIL.search(_CONSTRAINT_LABEL.sub(" ", body)):
            return match[0]
        return ""

    return _POLICY_LINE.sub(replace, text)


_LOG_ESCAPE = re.compile(r"""\\(?:u([0-9A-Fa-f]{4})|(["'/\\nrtbf]))""")
_LOG_CONTROLS = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f"}
_MAX_LOG_LAYERS = 6


def _decode_log_escape(match: re.Match) -> str:
    return chr(int(match[1], 16)) if match[1] else _LOG_CONTROLS.get(match[2], match[2])


def _contains_sensitive(text: str, pattern: re.Pattern) -> bool:
    # Check raw text first. A nested JSON log can escape its keys, quotes
    # or delimiters. Inspect only in memory, never store the decoded copy.
    # Consume one escape per pair, so a literal backslash survives its own layer.
    for depth in range(_MAX_LOG_LAYERS + 1):
        if PRIVATE.search(text) and pattern.search(_without_policy_lines(text)):
            return True
        if "\\" not in text:
            return False
        if depth == _MAX_LOG_LAYERS:
            # Fail closed on still-encoded JSON, not a decoded Windows path.
            return '"' in text and bool(_LOG_ESCAPE.search(text))
        # Remove the outer string delimiters with their layer. A log fragment
        # embedded in ordinary prose still needs its escapes inspected.
        layer = text[1:-1] if text.startswith('"') and text.endswith('"') else text
        decoded = _LOG_ESCAPE.sub(_decode_log_escape, layer)
        if decoded == layer:
            return False
        text = decoded


def has_private_content(text: str) -> bool:
    return _contains_sensitive(text, PRIVATE)


def has_credential_content(text: str) -> bool:
    return _contains_sensitive(text, _CREDENTIAL)


_REFUSAL_ADVERB = r"(?:还是|暂时|暂|先|就|也|都)"
_REFUSAL_VERB = r"不(?:要|用|需要?|必|再|想|能|允许|可|许)?(?:记|存档|存|留档)"
_CLAUSE_END = r"(?=[，。！？；：、,.!?;:]|$)"
READ_ONLY = re.compile(r"(?:别|请勿|禁止|不(?:要|再|用)?)(?:存|记)(?:下)?[这该本]一?[条句个](?:偏好|信息|内容|规则|要求|决定|记忆)?"
                       rf"{_CLAUSE_END}|(?:不要|别|无需|禁止|不准|不允许|不用)(?:再|先|去)?(?:写入?|修改|新建|创建|更新)(?:任何)?(?:文件|账本|记忆)"
                       r"|(?:不要|别|不用|无需|禁止|不准|不得|请勿|不需要|不必|不想|不能|不允许|不可|不许)"
                       r"(?:再)?(?:记|存档|存|留档)(?:下来|下|到|入|进)?"
                       rf"(?:长期|记忆|工作区|会话|账本|(?:这一?[条句个]|它)?了?吧?{_CLAUSE_END})"
                       rf"|[这该本]一?[条句个]{_REFUSAL_ADVERB}?{_REFUSAL_VERB}(?:下来)?了?吧?{_CLAUSE_END}"
                       # Bare 不存/不记 needs an adverb or a closing particle in its own clause.
                       rf"|(?:^|[，,。！!；;：:、\s])(?:{_REFUSAL_ADVERB}{_REFUSAL_VERB}(?:下来)?了?吧?"
                       rf"|{_REFUSAL_VERB}(?:下来了?吧?|了吧?|吧)){_CLAUSE_END}"
                       r"|(?:不要|别|不用|无需|禁止|不准|不允许|不能|不得|请勿|不可|不许|不必|不需要|不想)"
                       r"[^。！？；\r\n]{0,24}?(?:记住|记忆|记录(?!\s*日志(?=[，。！？；、,.!?;]|$))|记下|记到|记进|记入|"
                       r"保存|存储|存入|存到|存进|存起来|存下|持久化|留存|写进账本)"
                       r"|不(?:要|再|用|必)?(?:写入|存到|保存|记录|记下|存入|持久化|留存|记入)(?:到|入|进)?(?:长期|记忆|工作区|会话|档案|账本|[，。！？；,.!]|$)"
                       r"|(?:只|仅)(?:在|限|限于|用于)?(?:当前|这次|本次|本轮|这个|此次)(?:聊天|对话|会话|任务)"
                       r"|(?:仅|只)(?:限于?|在|对|用于?)?(?:本轮|这轮|本回合|这回|这一轮|本次|这次|此次|这一条|本条|当前轮)"
                       r"|\b(?:(?:just|only) (?:for )?this (?:turn|time|once)|this time only|for this (?:turn|session) only)\b"
                       r"|仅做只读|只读(?:检查|分析|审查)"
                       r"|\b(?:do not|don['’]t|never) (?:remember|save|store|retain|persist|memorize|"
                       r"(?:write|change|create|edit) (?:any )?files)\b|\b(?:this (?:chat|session|turn) only)\b", re.I)


def intent_text(text: str) -> str:
    """Normalize separators for classification only. Store the user's original value."""
    text = re.sub(r"[\s\u200b-\u200d\u2060\ufeff]+", " ", text).strip()
    return re.sub(r"(?<=[\u3400-\u9fff]) | (?=[\u3400-\u9fff])", "", text)


# Suppress only a completed past report before an explicit new request.
# Keep every other clause (especially a separate opt-out) in the policy check.
_PAST_READ_ONLY = re.compile(
    r"(?:上轮|上一轮|上次|这轮|本轮|我)(?:我)?(?:已(?:经)?)?(?:按(?:照)?你的要求|依照你的要求)"
    r"(?:进行(?:了)?|做(?:了)?)?只读(?:检查|分析|审查)[，,]\s*(?:没有|未)(?:写入长期记忆|修改任何文件)")
_NEW_REQUEST = re.compile(r"(?:现在|接下来|这次|本次|这一轮)(?:我(?:希望|需要|想让)|请|麻烦)你?")


def excludes_memory(text: str) -> bool:
    if "只读" in text and (pivot := _NEW_REQUEST.search(text)):
        text = _PAST_READ_ONLY.sub("", text[:pivot.start()]) + text[pivot.start():]
    return bool(READ_ONLY.search(text) or READ_ONLY.search(intent_text(text)))


def observe_early_user_row(state: dict, info: dict, *, pre: bool) -> None:
    """Retain the latest unhandled user position and first sighting, never the text.

    A guard, tool or stop callback can see a new user row first. An older
    view cannot advance its policy, consume its receipt, or restart its clock.
    """
    users = info.get("requests") or []
    previous = state.get("early_user_row")
    explicit = bool(users and info.get("last_user_explicit", True))
    idx, value = users[-1] if users else (None, "")
    step = idx if type(idx) is int and idx >= 0 else None
    pos = [len(users), step, sha256_text(value.strip())]
    if previous:
        if step is not None and previous[1] is not None:
            delta = step - previous[1]
        else:
            delta = len(users) - previous[0]
        if not explicit or delta < 0:
            info["behind_observation"] = True
            state["memory_read_only"] = True
            return
        if delta == 0:
            info["observed_ns"] = previous[3]
            info["unhandled_primary"] = previous[4] and pos[2] == previous[2]
            return
    if pre or not explicit:
        return
    high = int(state.get("transcript_high") or 0)
    if "seen_user_steps" in state and step is not None:
        if step <= max(state["seen_user_steps"], default=-1):
            return
        if (state.get("request_confirmed") and step == state.get("request_step")
                and pos[2] == state.get("live_prompt_hash")):
            return
    elif (len(users) <= high or (state.get("pending_turns") and pos[2] == state.get("live_prompt_hash"))):
        return
    eligible = high > 0 and len(users) == high + 1 and not state.get("pending_turns")
    state["early_user_row"] = [*pos, info.get("received_ns") or time.time_ns(), bool(eligible)]


def observe_refusal(state: dict, info: dict, *, pre=False) -> bool:
    """Keep consent independent of whichever hook happens to advance the turn counter."""
    users = info.get("requests") or []
    index, text = users[-1] if users else (None, "")
    index = index if type(index) is int and index >= 0 else None
    indexed = "seen_user_steps" in state
    slot = state.get("request_step")
    barrier = state.get("refusal_cursor")

    # A guard may see the refusal before normal event processing, followed by
    # a shorter transcript. Only a later, accepted primary can lift it.
    if barrier and pre and info.get("input_ready"):
        if indexed and barrier[1] is not None:
            later = slot is not None and slot > barrier[1]
        else:
            later = (len(users) > barrier[0] and not info.get("legacy_cold_history")
                     and not info.get("legacy_secondary"))
        if later:
            state.pop("refusal_cursor")
            barrier = None

    if users and info.get("last_user_explicit", True) and excludes_memory(text):
        if indexed and index is not None:
            known = max(state.get("seen_user_steps", ()), default=-1)
            current = (index >= known and (slot is None or index >= slot)
                       and (not barrier or barrier[1] is None or index >= barrier[1]))
        else:
            known = int(state.get("transcript_high") or 0) + int(state.get("pending_turns") or 0)
            current = len(users) >= max(known, barrier[0] if barrier else 0)
        if current:
            barrier = state["refusal_cursor"] = [len(users), index]
            state["legacy_mid_turn"] = False
            held = state.get("suspended_policy")
            if held and held[0] == index:
                state["suspended_policy"] = [index, True]
    if not barrier:
        return False
    state["memory_read_only"] = True
    info["refused"] = True
    return True


def restricted_workspace(workspace_key: str) -> bool:
    if workspace_key == "__no_workspace__":
        return False
    if workspace_key.startswith("__workspace_set__-"):
        return False  # Individual roots are checked in restricted_context before constructing the key.
    root = Path(workspace_key).expanduser().absolute()
    # A directory junction must not hide a local-only ancestor.
    return any(RESTRICTED_PATH.search(str(base)) or any(
        (p / ".codex-bridge-local-only").is_file() for p in (base, *base.parents))
        for base in {root, root.resolve()})


def restricted_context(paths) -> bool:
    """The host supplies one transcript for all open roots; it cannot safely be split by root."""
    return isinstance(paths, list) and any(
        restricted_workspace(item.strip()) for item in paths if isinstance(item, str) and item.strip())


def get_plugin_root() -> Path:
    return Path(__file__).resolve().parent.parent


def get_data_dir() -> Path:
    env_override = os.environ.get("CONTEXT_ANCHOR_DATA_DIR") or os.environ.get("PLUGIN_DATA")
    if env_override:
        return Path(env_override).expanduser().absolute()
    plugin_data_dir = Path.home() / ".gemini" / "antigravity" / "plugin_data" / "context-anchor"
    legacy_dir = Path.home() / ".gemini" / "antigravity" / "context-anchor-state"
    if plugin_data_dir.exists() or not legacy_dir.exists():
        return plugin_data_dir
    return legacy_dir


def _read_json_file(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def load_config(plugin_root: Path | None = None, data_dir: Path | None = None) -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    root = plugin_root or get_plugin_root()
    default_file = _read_json_file(root / "config.default.json")
    if default_file:
        cfg.update(default_file)
    if data_dir is not None:
        user_file = _read_json_file(data_dir / "config.json")
        if user_file:
            cfg.update(user_file)
    return cfg


def _workspace_roots(workspace_paths: Any) -> list[str]:
    if not isinstance(workspace_paths, list):
        return []
    return sorted({os.path.normcase(os.path.abspath(os.path.expanduser(item.strip()))).replace("\\", "/")
                   for item in workspace_paths if isinstance(item, str) and item.strip()})


def normalize_workspace_key(workspace_paths: Any) -> str:
    roots = _workspace_roots(workspace_paths)
    if len(roots) > 1:
        # A folder set owns its own store. Never select an arbitrary first root.
        return "__workspace_set__-" + sha256_text(json.dumps(roots))
    return roots[0] if roots else "__no_workspace__"


def ambiguous_scope(paths, state: dict) -> bool:
    """An established conversation may not cross scopes, even when adding one folder."""
    key = normalize_workspace_key(paths)
    if state.get("local_only_notice") or state.get("workspace_key", key) != key:
        return True
    if not key.startswith("__workspace_set__-"):
        return False
    return any(not isinstance(item, str) or not item.strip() or not Path(item.strip()).is_absolute()
               or not Path(item.strip()).is_dir() for item in paths)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def measure_ledger(text: str) -> tuple[int, int]:
    """Return (line_count, utf8_byte_count) for backward compatibility."""
    metrics = measure_ledger_metrics(text)
    return metrics["lines"], metrics["bytes"]


def measure_ledger_metrics(text: str) -> dict[str, int]:
    """Budget the L1 body independently of the derived index."""
    return text_metrics(strip_l2_index(text))


def text_metrics(text: str) -> dict[str, int]:
    if not text:
        return {"lines": 0, "chars": 0, "bytes": 0}
    return {
        "lines": len(text.splitlines()),
        "chars": len(text),
        "bytes": len(text.encode("utf-8")),
    }


def is_paused(text: str) -> bool:
    return bool(PAUSED_RE.search(text))


def strip_l2_index(text: str) -> str:
    return L2_INDEX_BLOCK_RE.sub("\n", text)


def is_template_only(text: str) -> bool:
    core = re.sub(r"<!--.*?-->", "", strip_l2_index(text), flags=re.DOTALL)
    markers = TEMPLATE_PLACEHOLDER_MARKERS + V03_PLACEHOLDERS + LEGACY_TEMPLATE_PLACEHOLDER_MARKERS
    for line in core.splitlines():
        if re.match(r"^\s*#{1,6}(?:\s|$)", line):
            continue
        for marker in markers:
            line = line.replace(marker, "")
        if re.sub(r"^\s*[-*+]\s*", "", line).strip():
            return False
    return True


def retry_directory_cleanup(remove) -> None:
    """Windows can briefly report a nonempty directory after its last file is removed."""
    for attempt in range(5):
        try:
            remove()
            return
        except OSError as exc:
            if getattr(exc, "winerror", None) != 145 or attempt == 4:
                raise
            time.sleep(0.05)


class RetryingTemporaryDirectory(tempfile.TemporaryDirectory):
    def __init__(self, *, dir=None):
        super().__init__(dir=dir, ignore_cleanup_errors=True)

    def cleanup(self):
        # Retry explicitly so persistent errors remain visible. The standard
        # finalizer provides best-effort cleanup if the owner is interrupted.
        try:
            if os.path.lexists(self.name):
                retry_directory_cleanup(lambda: shutil.rmtree(self.name))
        finally:
            super().cleanup()


def atomic_write_text(path: Path, text: str, *, expected: bytes | None = None, create_only=False) -> None:
    """Guard automatic merges against an intervening editor, preserving original newlines."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text if expected is not None else text.replace("\r\n", "\n").replace("\r", "\n"))
        if create_only:
            # Publish a complete file without replacing a ledger created concurrently.
            os.link(tmp_path, path)
            tmp_path.unlink()
            return
        # Brief Windows sharing violations from the host or a file indexer.
        for attempt in range(5):
            try:
                if expected is not None and (path.resolve() != path or path.is_symlink()
                                             or path.stat().st_nlink != 1 or path.read_bytes() != expected):
                    raise FileExistsError("Ledger changed during automatic update")
                os.replace(tmp_path, path)
                break
            except PermissionError as exc:
                if getattr(exc, "winerror", None) not in (5, 32, 33) or attempt == 4:
                    raise
                time.sleep(.015 * (2 ** attempt))
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except Exception:
            pass
        raise


def atomic_write_json(path: Path, payload: Any) -> None:
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


# ---------------------------------------------------------------------------
# L2 Topic Memories (`memories/*.md`) — Zero-Dependency Frontmatter & Indexing
# ---------------------------------------------------------------------------

CARD_TYPES = ("project", "feedback", "user", "reference")


def workspace_memories_dir(data_dir: Path, workspace_key: str) -> Path | None:
    if workspace_key == "__no_workspace__":
        return None
    slug = sanitize_memory_slug(Path(workspace_key).name)[:40]
    return data_dir / "workspaces" / f"{slug}-{sha256_text(workspace_key)[:20]}" / "memories"


def touch_workspace(mem_dir: Path, workspace_key: str) -> None:
    mem_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(mem_dir.parent / "workspace.json", {
        "workspaceKey": workspace_key, "updatedAt": datetime.now(timezone.utc).isoformat(),
    })
    # This is a derived view. Rebuild under the workspace lock, never from a stale
    # per-conversation cache. Keep it beside memories/ so it cannot index itself.
    with file_lock(mem_dir.parent / "index.lock"):
        lines = ["# Workspace memory", ""]
        cards = scan_memories_dir(mem_dir)
        for card in sorted(cards, key=lambda c: c["updated"], reverse=True):
            title = _escape_md_cell(card["title"], 50).replace("]", " ")
            hook = _escape_md_cell(card["summary"] or card["trigger"], 90)
            row = f'- [{title}](memories/{card["filename"]}) — {card["type"]} · {hook}'
            if len(lines) >= 199 or len(("\n".join(lines + [row]) + "\n").encode()) > 24900:
                lines.append(f'> {len(cards) - len(lines) + 2} more cards. Review and compact the index.')
                break
            lines.append(row)
        atomic_write_text(mem_dir.parent / "MEMORY.md", "\n".join(lines) + "\n")


def resolve_memories_dir(ledger_path: Path) -> Path:
    return ledger_path.parent / "memories"


def sanitize_memory_slug(name: str) -> str:
    raw = name.strip()
    if raw.lower().endswith(".md"):
        raw = raw[:-3]
    cleaned = SAFE_SLUG_RE.sub("_", raw).strip("._-")
    return cleaned or "memory"


def _unquote(value: str) -> str:
    v = value.strip()
    if len(v) >= 2 and ((v[0] == '"' and v[-1] == '"') or (v[0] == "'" and v[-1] == "'")):
        return v[1:-1].strip()
    return v


def _parse_keyword_list(raw: str) -> list[str]:
    v = raw.strip()
    if not v:
        return []
    if v.startswith("[") and v.endswith("]"):
        inner = v[1:-1].strip()
        if not inner:
            return []
        parts = re.split(r"[,，;；]", inner)
    else:
        parts = re.split(r"[,，;；]", v)
    out: list[str] = []
    seen: set[str] = set()
    for part in parts:
        kw = _unquote(part)
        if kw and kw.lower() not in seen:
            seen.add(kw.lower())
            out.append(kw)
    return out


def parse_memory_card(path: Path, *, include_body: bool = False) -> dict[str, Any]:
    """Parse an L2 memory markdown file and its optional YAML frontmatter."""
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    lines = text.splitlines()
    meta: dict[str, Any] = {}
    body_lines = lines

    if lines and lines[0].strip() == "---":
        end_idx = None
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                end_idx = idx
                break
        if end_idx is not None:
            fm_lines = lines[1:end_idx]
            body_lines = lines[end_idx + 1 :]
            current_list_key: str | None = None
            for fl in fm_lines:
                stripped = fl.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if stripped.startswith("- ") and current_list_key == "keywords":
                    kw = _unquote(stripped[2:])
                    if kw:
                        meta.setdefault("keywords", []).append(kw)
                    continue
                if ":" in fl:
                    k, v = fl.split(":", 1)
                    key = k.strip().lower()
                    val = v.strip()
                    if key == "keywords":
                        parsed_kws = _parse_keyword_list(val)
                        meta["keywords"] = parsed_kws
                        current_list_key = "keywords" if not parsed_kws and not val else None
                    else:
                        meta[key] = _unquote(val)
                        current_list_key = None

    title = str(meta.get("title") or meta.get("name") or "").strip()
    if not title:
        for bl in body_lines:
            s = bl.strip()
            if s.startswith("#"):
                title = s.lstrip("#").strip()
                break
    if not title:
        title = path.stem

    summary = str(meta.get("summary") or meta.get("description") or "").strip()
    if not summary:
        for bl in body_lines:
            s = bl.strip()
            if s and not s.startswith("#") and not s.startswith("<!--"):
                summary = s.lstrip("-* ").strip()[:100]
                break

    updated = str(meta.get("updated") or "").strip()
    if not updated:
        try:
            updated = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%d")
        except Exception:
            updated = ""

    raw_kws = meta.get("keywords")
    keywords: list[str] = []
    if isinstance(raw_kws, list):
        seen_k: set[str] = set()
        for item in raw_kws:
            kw = _unquote(str(item))
            if kw and kw.lower() not in seen_k:
                seen_k.add(kw.lower())
                keywords.append(kw)

    metrics = text_metrics(text)
    expires = meta.get("expires", "")
    inactive = meta.get("status", "").casefold() in {
        "archived", "completed", "retired", "superseded", "forgotten", "done", "已完成", "已撤销", "已归档"}
    if expires:
        try:
            inactive |= datetime.strptime(expires, "%Y-%m-%d").date() <= datetime.now().date()
        except ValueError:
            inactive = True
    return {
        "inactive": inactive,
        **({"body": "\n".join(body_lines)} if include_body else {}),
        "sensitive": bool(PRIVATE.search(path.name) or has_private_content(text)),
        "type": meta.get("type") if meta.get("type") in CARD_TYPES else "reference",
        "content_hash": sha256_text(text),
        "filename": path.name,
        "rel_path": f"memories/{path.name}",
        "path": str(path),
        "title": title,
        "trigger": str(meta.get("trigger") or "").strip(),
        "keywords": keywords,
        "updated": updated,
        "summary": summary,
        "lines": metrics["lines"],
        "chars": metrics["chars"],
        "bytes": metrics["bytes"],
    }


def scan_l2_memories(ledger_path: Path) -> list[dict[str, Any]]:
    return scan_memories_dir(resolve_memories_dir(ledger_path))


def memory_card_paths(mem_dir: Path) -> list[Path]:
    try:
        if mem_dir.is_symlink() or mem_dir.resolve() != mem_dir.parent.resolve() / mem_dir.name:
            return []
        paths = [p for p in mem_dir.iterdir() if p.suffix.lower() == ".md" and not p.is_symlink()
                 and p.is_file() and p.resolve().parent == mem_dir.resolve() and p.stat().st_size <= 262144]
    except FileNotFoundError:
        return []
    return sorted(paths, key=lambda p: (p.name.lower(), p.name))


def scan_memories_dir(mem_dir: Path | None) -> list[dict[str, Any]]:
    cards = []
    if mem_dir is not None:
        for path in memory_card_paths(mem_dir):
            try:
                card = parse_memory_card(path)
                if not card["sensitive"] and not card["inactive"]:
                    cards.append(card)
            except OSError:
                continue
    return cards


def format_memory_card(
    title: str,
    body: str,
    trigger: str = "",
    keywords: list[str] | None = None,
    summary: str = "",
    updated: str = "",
    card_type: str = "reference",
) -> str:
    clean_kws = [k.strip() for k in (keywords or []) if k and k.strip()]
    date_str = updated.strip() or datetime.now().strftime("%Y-%m-%d")
    kw_line = ", ".join(clean_kws)
    fm_lines = [
        "---",
        f"title: {title.strip()}",
        f"type: {card_type}",
        f"trigger: {trigger.strip()}",
        f"keywords: [{kw_line}]",
        f"updated: {date_str}",
        f"summary: {summary.strip()}",
        "---",
        "",
    ]
    clean_body = body.strip()
    if not clean_body:
        clean_body = f"# {title.strip()}\n"
    return "\n".join(fm_lines) + clean_body + "\n"


def _escape_md_cell(value: str, max_len: int = 120) -> str:
    flat = re.sub(r"\s+", " ", value.strip()).replace("|", "\\|")
    if max_len > 0 and len(flat) > max_len:
        return flat[: max_len - 1].rstrip() + "…"
    return flat or "—"


def render_live_index(cards: list[dict[str, Any]], scope: str, max_entries: int,
                      max_chars: int) -> tuple[str, int]:
    if not cards:
        return "", 0
    title = "Workspace Shared Memory Index" if scope == "workspace" else "Session L2 Index"
    rows = [
        f"## {title} (scope={scope})",
        "Use `read_file` on the listed path before acting.",
        "| File | Type | Read before | Summary | Updated |",
        "| --- | --- | --- | --- | --- |",
    ]
    total = len(cards)
    def footer(count: int) -> str:
        return f"> Showing {count}/{total} L2 memory cards."
    shown = 0
    for card in cards[:max(0, max_entries)]:
        path = card["path"] if scope == "workspace" else card["rel_path"]
        file_cell = path.replace("|", "\\|")
        cells = [f"`{file_cell}`", card["type"],
                 _escape_md_cell(card.get("trigger") or card["title"], 80),
                 _escape_md_cell(card.get("summary") or card["title"], 100),
                 _escape_md_cell(card["updated"], 20)]
        row = "| " + " | ".join(cells) + " |"
        proposed = rows + [row]
        if shown + 1 < total:
            proposed.append(footer(shown + 1))
        if len("\n".join(proposed)) > max_chars:
            break
        rows.append(row)
        shown += 1
    if shown < total:
        rows.append(footer(shown))
    result = "\n".join(rows)
    if len(result) > max_chars:
        return footer(0)[:max(0, max_chars)], 0
    return result, shown


def render_l2_index_block(cards: list[dict[str, Any]], max_entries: int = 30,
                          max_chars: int = 2500) -> str:
    # A standalone prohibition copied into a table cell would make the
    # persisted ledger sensitive. Keep the full text in the card and live view.
    indexed = [dict(card, summary=card["title"]) if _POLICY_LINE.fullmatch(card.get("summary", ""))
               else card for card in cards]
    table, _ = render_live_index(indexed, "session", max_entries, max_chars)
    return f"{L2_INDEX_START}\n{table}\n{L2_INDEX_END}" if cards else ""


def apply_l2_index_to_text(ledger_text: str, cards: list[dict[str, Any]],
                           max_entries: int = 30, max_chars: int = 2500) -> str:
    core = strip_l2_index(ledger_text)
    block = render_l2_index_block(cards, max_entries, max_chars)
    if not block:
        return core
    return f"{core.rstrip()}\n\n{block}\n"


def sync_l2_index(ledger_path: Path, max_entries: int = 30, max_chars: int = 2500) -> dict[str, Any]:
    cards = scan_l2_memories(ledger_path)
    original = ledger_path.read_text(encoding="utf-8-sig")
    updated = apply_l2_index_to_text(original, cards, max_entries, max_chars)
    if updated != original:
        atomic_write_text(ledger_path, updated)
    _, shown = render_live_index(cards, "session", max_entries, max_chars)
    return {"path": str(ledger_path), "l2_count": len(cards), "shown": shown,
            "truncated": shown < len(cards), "changed": updated != original}


def is_l2_index_in_sync(ledger_path: Path, max_entries: int = 30, max_chars: int = 2500) -> bool:
    if not ledger_path.is_file():
        return False
    original = ledger_path.read_text(encoding="utf-8-sig")
    return apply_l2_index_to_text(original, scan_l2_memories(ledger_path), max_entries, max_chars) == original


def cards_fingerprint(cards: list[dict[str, Any]]) -> str:
    entries = sorted((c.get("scope", ""), os.path.normcase(c["path"]), c["content_hash"]) for c in cards)
    return sha256_text(json.dumps(entries))


def valid_keyword(keyword: str) -> bool:
    kw = keyword.strip()
    return bool(kw) and (not kw.isascii() or len(kw) >= 2)


def _keyword_matches_text(keyword: str, user_text: str, lowered_user_text: str) -> bool:
    kw = keyword.strip().lower()
    if not valid_keyword(kw):
        return False
    if kw.isascii():
        return bool(re.search(r"(?<![a-z0-9_])" + re.escape(kw) + r"(?![a-z0-9_])", lowered_user_text))
    return kw in lowered_user_text


def match_l2_memories(cards: list[dict[str, Any]], user_input: str, max_matches: int = 4,
                      context: str = "") -> list[dict[str, Any]]:
    scored = []
    current, previous = user_input.lower(), context.lower()
    for card in cards:
        keywords = card["keywords"]
        hits = [kw for kw in keywords if _keyword_matches_text(kw, user_input, current)]
        background = [kw for kw in keywords if kw not in hits and _keyword_matches_text(kw, context, previous)]
        matched = hits + background
        if matched:
            rank = (-len(hits), -len(matched), -max(map(len, matched)), card["path"])
            scored.append((rank, dict(card, matched_keywords=matched)))
    scored.sort(key=lambda pair: pair[0])
    return [card for _, card in scored[:max(0, max_matches)]]


# A package name such as Next.js does not request another step or prior context.
NEXT_CUE = r"next(?!\.[a-z])"


def recall_context(prompt: str, transcript: dict[str, Any], ledger_core: str) -> str:
    cues = rf"继续|按上轮|接着|下一步|\b(?:continue|proceed|{NEXT_CUE})\b"
    if not prompt or (len(prompt) > 30 and not re.search(cues, prompt, re.I)):
        return ""
    recent = transcript["recent_user_inputs"]
    if recent and recent[-1].strip() == prompt.strip():
        recent = recent[:-1]
    recent = [s for s in recent if not has_private_content(s)]
    if re.search(cues, prompt, re.I):
        # Repeated short confirmations should not displace the last meaningful topic.
        for _, text in reversed(transcript.get("requests", [])):
            if not text or text.strip() == prompt.strip() or has_private_content(text) or re.fullmatch(
                    r"(?:继续|继续吧|接着|下一步|行|好|好的|可以|确认|收到|明白了?|嗯|就按这个|continue|next|ok|yes|got it)[。！.!]?", text, re.I):
                continue
            if text not in recent:
                recent.insert(0, text)
            break
    sections = re.findall(r"^##\s+(?:1\.\s+Goal & Scope|3\.\s+Task Progress|4\.\s+Current Consensus|6\.\s+Active Files & Next)\s*$\n(.*?)(?=^##\s|\Z)",
                          ledger_core, re.M | re.S | re.I)
    return "\n".join(recent + sections)


def copy_memories_dir(src_ledger: Path, dst_ledger: Path) -> tuple[int, list[str]]:
    src_dir, dst_dir = resolve_memories_dir(src_ledger), resolve_memories_dir(dst_ledger)
    copied, errors = 0, []
    try:
        for path in memory_card_paths(src_dir):
            try:
                content = path.read_text(encoding="utf-8-sig")
                if PRIVATE.search(path.name) or has_private_content(content):
                    continue
                dest = dst_dir / path.name
                atomic_write_text(dest, content)
                if dest.read_text(encoding="utf-8") != content:
                    raise OSError("copy verification failed")
                copied += 1
            except (OSError, UnicodeError) as exc:
                errors.append(f"{path}: {exc}")
    except OSError as exc:
        errors.append(f"{src_dir}: {exc}")
    return copied, errors


# ---------------------------------------------------------------------------
# Transcript, Registry, Fork Detection & Ledger Resolution
# ---------------------------------------------------------------------------

WRITE_TOOLS = {"write_file", "edit_file", "write_to_file", "replace_file_content", "multi_replace_file_content"}


def tool_target(call: dict[str, Any]) -> str:
    args = call.get("args", call.get("arguments", {}))
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return ""
    if isinstance(args, dict):
        for key in ("Path", "TargetFile", "AbsolutePath", "path", "file_path"):
            value = args.get(key)
            if not isinstance(value, str):
                continue
            value = value.strip()
            if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
                # A transcript can wrap each argument in its own JSON string literal.
                try:
                    decoded = json.loads(value)
                except ValueError:
                    decoded = None
                value = (decoded if isinstance(decoded, str) else value[1:-1]).strip()
            if value:
                return value
    return ""


def transcript_calls(step: dict[str, Any]) -> list[dict[str, Any]]:
    calls = step.get("tool_calls", step.get("toolCalls", []))
    if not calls:
        single = step.get("toolCall") or step.get("tool_call")
        if single:
            calls = [single]
        elif step.get("type", "").lower() in WRITE_TOOLS | {"tool_call", "tool_use"}:
            calls = [dict(step, name=step.get("tool_name") or step.get("name") or step["type"].lower())]
    if not isinstance(calls, list):
        return []
    # Function wrappers carry the call ID outside the function's name and arguments.
    return [{**call, **call["function"]} if isinstance(call.get("function"), dict) else call
            for call in calls if isinstance(call, dict)]


def _call_id(event):
    for key in ("tool_call_id", "toolCallId", "call_id", "callId", "id"):
        value = event.get(key)
        if isinstance(value, (str, int)) and value != "":
            return value
    return None


@dataclass
class _CallBatch:
    line: int
    step_index: int | None
    call_ids: list[str | int | None]
    write_targets: dict[int, str]  # 1-based offset, including non-write calls in the numbering


@dataclass
class _ToolReceipt:
    line: int
    step_index: int | None
    call_id: str | int | None
    success: bool


def _matches_ledger(target, active_ledger, cwd):
    if active_ledger is None:
        return target.replace("\\", "/").rsplit("/", 1)[-1].lower() == "memory_ledger.md"
    try:
        path = Path(target).expanduser()
        if not path.is_absolute():
            if not cwd:
                return False
            path = Path(cwd).expanduser() / path
        # Normalize dot segments and Windows case without opening arbitrary transcript targets.
        return os.path.normcase(os.path.abspath(path)) == os.path.normcase(os.path.abspath(active_ledger))
    except (OSError, RuntimeError, ValueError):
        return False


def _match_batch(batch, by_id, anonymous, claimed):
    """Pair all calls before considering write targets or success, so even a failed read owns its slot."""
    matched = {}
    start = batch.step_index
    offsets = range(1, len(batch.call_ids) + 1)
    for offset, call_id in enumerate(batch.call_ids, 1):
        if call_id is None:
            continue
        for receipt in reversed(by_id.get(call_id, ())):
            if receipt.line <= batch.line or receipt.line in claimed:
                continue
            matched[offset] = receipt
            claimed.add(receipt.line)
            break
    if start is None:
        return matched

    # An identified call can displace an anonymous result from its expected step.
    remaining = []
    for offset in offsets:
        receipt = anonymous.get(start + offset)
        if not receipt or receipt.line <= batch.line or receipt.line in claimed:
            continue
        if offset in matched:
            remaining.append(receipt)
        else:
            matched[offset] = receipt
            claimed.add(receipt.line)
    if len(remaining) == 1 and len(matched) == len(offsets) - 1:
        missing = next(offset for offset in offsets if offset not in matched)
        matched[missing] = remaining[0]
        claimed.add(remaining[0].line)
    return matched


def _ledger_write_count(batches, receipts, active_ledger, cwd):
    by_id, anonymous = {}, {}
    for receipt in receipts:
        if receipt.call_id is not None:
            by_id.setdefault(receipt.call_id, []).append(receipt)
        elif receipt.step_index is not None:
            anonymous[receipt.step_index] = receipt
    count = 0
    claimed = set()
    for batch in batches:
        matched = _match_batch(batch, by_id, anonymous, claimed)
        for offset, target in batch.write_targets.items():
            # A completed plan only proves intent. PostToolUse tracks its own evidence separately.
            if offset not in matched or not matched[offset].success:
                continue
            if _matches_ledger(target, active_ledger, cwd):
                count += 1
    return count


def _extract_user_request(text: str) -> str:
    flags = re.DOTALL | re.IGNORECASE
    request = re.search(r"<USER_REQUEST>(.*?)</USER_REQUEST>", text, flags)
    if request:
        return request.group(1).strip()
    return re.sub(r"<(ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|USER_CONTEXT)>.*?</\1>", "", text, flags=flags).strip()


_TRUNCATED = re.compile(r"<truncated \d+ (?:bytes|characters|chars)>", re.I)


def _complete_requests(path: Path, requests: list) -> None:
    """Recover only truncated user steps with a matching index, prefix and suffix in the sibling log."""
    if path.name != "transcript.jsonl":
        return
    missing = {index: pos for pos, (index, text) in enumerate(requests)
               if isinstance(index, int) and _TRUNCATED.search(text)}
    if not missing:
        return
    full = path.with_name("transcript_full.jsonl")
    try:
        if not full.is_file() or full.is_symlink() or full.resolve() != full.absolute():
            return
        with full.open(encoding="utf-8-sig", errors="replace") as stream:
            for line in stream:
                if '"USER_INPUT"' not in line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict) or event.get("type") != "USER_INPUT":
                    continue
                index = event.get("step_index")
                if not isinstance(index, int) or index not in missing:
                    continue
                pos = missing[index]
                prefix, suffix = _TRUNCATED.split(requests[pos][1], maxsplit=1)
                body = _extract_user_request(str(event.get("content") or ""))
                if (prefix.strip() and suffix.strip() and body.startswith(prefix.rstrip())
                        and body.endswith(suffix.lstrip()) and not _TRUNCATED.search(body)):
                    requests[pos] = (index, body)
                    del missing[index]
                if not missing:
                    break
    except OSError:
        return


def parse_transcript(transcript_path: str | Path | None, active_ledger: str | Path | None = None,
                     cwd: str | Path | None = None) -> dict[str, Any]:
    result = {
        "exists": False, "total_lines": 0, "first_step_index": None, "max_step_index": -1,
        "user_turns": 0, "checkpoint_count": 0, "max_checkpoint_step": -1,
        "recent_user_inputs": [], "requests": [], "current_turn_has_ledger_write": False,
        "current_turn_checkpoint": False, "current_turn_tool_calls": 0, "ledger_write_count": 0,
        "ends_with_user_request": False,
    }
    if not transcript_path:
        return result
    path = Path(transcript_path).expanduser()
    if not path.is_file():
        return result
    result["exists"] = True
    batches = []
    receipts = []
    with path.open(encoding="utf-8-sig", errors="replace") as stream:
        for line in stream:
            try:
                step = json.loads(line)
            except ValueError:
                continue
            if not isinstance(step, dict):
                continue
            result["total_lines"] += 1
            index = step.get("step_index")
            if isinstance(index, int):
                if result["first_step_index"] is None:
                    result["first_step_index"] = index
                result["max_step_index"] = max(result["max_step_index"], index)
            kind = step.get("type")
            result["ends_with_user_request"] = (
                kind == "USER_INPUT" and step.get("source") in (None, "USER_EXPLICIT", "USER")
                and step.get("status") in (None, "DONE") and not step.get("error"))
            if kind == "USER_INPUT":
                # Keep this separate from ends_with_user_request. A tool or
                # checkpoint may already follow a known outstanding user step.
                result["last_user_explicit"] = result["ends_with_user_request"]
                result.pop("delivery", None)
                batches.clear()
                receipts.clear()
                result["user_turns"] += 1
                inputs = result["recent_user_inputs"]
                inputs.append(_extract_user_request(str(step.get("content") or "")))
                result["requests"].append((index, inputs[-1]))
                del inputs[:-3]
                result.update(current_turn_tool_calls=0, current_turn_checkpoint=False)
            elif kind == "CHECKPOINT":
                result["checkpoint_count"] += 1
                result["current_turn_checkpoint"] = True
                if isinstance(index, int):
                    result["max_checkpoint_step"] = max(result["max_checkpoint_step"], index)
            elif kind == "GENERIC":
                receipts.append(_ToolReceipt(result["total_lines"], index if isinstance(index, int) else None,
                                             _call_id(step), step.get("status") == "DONE" and "error" not in step))
            else:
                calls = transcript_calls(step)
                if kind == "PLANNER_RESPONSE":
                    # Only the last visible response in this turn can identify a delivery.
                    result.pop("delivery", None)
                    if not calls and step.get("status") == "DONE" and not step.get("error"):
                        result["delivery"] = str(step.get("content") or "")[-6000:]
                if not calls:
                    continue
                result["current_turn_tool_calls"] += len(calls)
                batch = _CallBatch(result["total_lines"], index if isinstance(index, int) else None,
                                   [_call_id(call) for call in calls], {})
                batches.append(batch)
                for offset, call in enumerate(calls, 1):
                    if (step.get("error") or call.get("error") or step.get("status") in ("ERROR", "FAILED", "DENIED")
                            or call.get("status") in ("ERROR", "FAILED", "DENIED")
                            or str(call.get("name", "")).lower() not in WRITE_TOOLS):
                        continue
                    target = tool_target(call)
                    if target:
                        batch.write_targets[offset] = target
    result["ledger_write_count"] = _ledger_write_count(batches, receipts, active_ledger, cwd)
    result["current_turn_has_ledger_write"] = result["ledger_write_count"] > 0
    _complete_requests(path, result["requests"])
    result["recent_user_inputs"] = [text for _, text in result["requests"][-3:]]
    return result


def detect_fork(transcript_info: dict[str, Any], initial_num_steps: int = 0) -> bool:
    first_idx = transcript_info.get("first_step_index")
    total_lines = int(transcript_info.get("total_lines") or 0)
    init_steps = int(initial_num_steps or 0)

    if isinstance(first_idx, int) and first_idx >= 2:
        return True
    # An empty or late transcript is also possible in an ordinary chat. Wait for real branch evidence.
    if init_steps > 0 and total_lines > 0 and (init_steps - total_lines) >= 3 and (first_idx or 0) > 0:
        return True
    return False


def _safe_conv_id(conversation_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]", "_", conversation_id)
    if (cleaned != conversation_id or cleaned != cleaned.lower() or len(cleaned) > 100 or not cleaned.strip(".")
            or cleaned.endswith(".") or re.fullmatch(r"(?i:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", cleaned)):
        return "~" + sha256_text(conversation_id)
    return cleaned


@contextmanager
def file_lock(path: Path, *, timeout=2):
    """The OS releases this advisory lock even if the hook process terminates."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        stream.seek(0)
        if os.name == "nt":
            import msvcrt
        else:
            import fcntl
        deadline = time.monotonic() + timeout
        while True:
            try:
                if os.name == "nt":
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN) or time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
        try:
            yield
        finally:
            if os.name == "nt":
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)


def load_state(data_dir: Path, conversation_id: str) -> dict[str, Any]:
    safe_id = _safe_conv_id(conversation_id)
    directory = data_dir / "conversations"
    path = directory / f"{safe_id}.json"
    data = _read_json_file(path)
    if data is not None:
        return data
    if safe_id.startswith("~") and not os.path.lexists(path):
        # v0.3 used an unsuffixed name. Recover it only for its registered owner.
        previous = re.sub(r"[^A-Za-z0-9_.-]", "_", conversation_id)
        for filename in ("registry.json", "registry.v03.json"):
            registry = _read_json_file(data_dir / filename) or {}
            owners = {e["conversationId"] for e in registry.get("conversations", [])
                      if isinstance(e, dict) and isinstance(e.get("conversationId"), str)
                      and os.path.normcase(re.sub(r"[^A-Za-z0-9_.-]", "_", e["conversationId"])) == os.path.normcase(previous)}
            if owners == {conversation_id}:
                return _read_json_file(directory / f"{previous}.json") or {}
    return {}



def save_state(data_dir: Path, conversation_id: str, state: dict[str, Any]) -> None:
    path = data_dir / "conversations" / f"{_safe_conv_id(conversation_id)}.json"
    atomic_write_json(path, state)


def _registry_snapshot(data_dir: Path, max_entries: int) -> dict[str, Any]:
    directory = data_dir / "registry"
    legacy_path = data_dir / "registry.json"
    legacy = _read_json_file(legacy_path)
    if legacy is not None:
        for entry in legacy.get("conversations", []):
            if isinstance(entry, dict) and isinstance(entry.get("conversationId"), str):
                path = directory / f"{_safe_conv_id(entry['conversationId'])}.json"
                if not path.exists():
                    atomic_write_json(path, entry)
        # Under the registry lock, migration can be retried safely after interruption.
        legacy_path.replace(data_dir / "registry.v03.json")
    entries = {}
    files = {}
    for path in (data_dir / "registry").glob("*.json"):
        entry = _read_json_file(path)
        if entry and isinstance(entry.get("conversationId"), str):
            key = entry["conversationId"]
            entries[key], files[key] = entry, path
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    ordered = sorted(entries.values(), key=lambda e: _parse_iso_dt(e.get("updatedAt")) or epoch, reverse=True)
    if max_entries > 0:
        for entry in ordered[max_entries:]:
            path = files.get(entry["conversationId"])
            if path:
                path.unlink(missing_ok=True)
        ordered = ordered[:max_entries]
    return {"conversations": ordered}


def load_registry(data_dir: Path, max_entries: int | None = None) -> dict[str, Any]:
    if max_entries is None:
        max_entries = int(load_config(data_dir=data_dir)["registry_max_entries"])
    with file_lock(data_dir / "registry" / ".lock"):
        return _registry_snapshot(data_dir, max_entries)


def _parse_iso_dt(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def update_registry(
    data_dir: Path,
    entry: dict[str, Any],
    max_entries: int = 200,
) -> dict[str, Any]:
    stamped = dict(entry)
    stamped.setdefault("updatedAt", datetime.now(timezone.utc).isoformat())
    directory = data_dir / "registry"
    with file_lock(directory / ".lock"):
        atomic_write_json(directory / f"{_safe_conv_id(entry['conversationId'])}.json", stamped)
        if max_entries > 0 and sum(1 for _ in directory.glob("*.json")) > max_entries:
            _registry_snapshot(data_dir, max_entries)
    return stamped


def _resolve_candidate_ledger(entry: dict[str, Any]) -> Path | None:
    ledger_path = entry.get("ledgerPath")
    if isinstance(ledger_path, str) and ledger_path:
        p = Path(ledger_path)
        if p.is_file():
            return p
    artifact_dir = entry.get("artifactDir")
    if isinstance(artifact_dir, str) and artifact_dir:
        candidate = Path(artifact_dir) / "memory_ledger.md"
        if candidate.is_file():
            return candidate
    return None


def find_fork_parent(
    registry: dict[str, Any],
    conversation_id: str,
    workspace_key: str,
    current_step_ceiling: int,
    require_ledger: bool = False,
    max_age_hours: int | float = 48,
    current_first_step: int | None = None,
    parent_id: str | None = None,
) -> dict[str, Any] | None:
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=float(max_age_hours)) if max_age_hours and max_age_hours > 0 else None

    fork_point = current_first_step if current_first_step is not None else current_step_ceiling
    candidates: list[tuple[dict[str, Any], Path | None, bool]] = []
    for item in registry.get("conversations", []):
        if not isinstance(item, dict):
            continue
        if item.get("conversationId") == conversation_id:
            continue
        if item.get("workspaceKey") != workspace_key:
            continue
        if parent_id:
            if item.get("conversationId") != parent_id:
                continue
        else:
            first, last = item.get("firstStepIndex", 0), item.get("lastStepIndex", -1)
            # The registry tracks invocations, so the parent can lag a burst of tool steps.
            if first >= fork_point or last < 0 or not -64 <= last - fork_point <= 10:
                continue
        dt = _parse_iso_dt(item.get("updatedAt"))
        if not parent_id and cutoff is not None and (dt is None or dt < cutoff):
            continue
        resolved_ledger = _resolve_candidate_ledger(item)
        substantive = False
        if resolved_ledger is not None:
            try:
                text = resolved_ledger.read_text(encoding="utf-8-sig")
                substantive = bool(text) and not is_template_only(text) and not is_paused(text) and not has_private_content(text)
            except Exception:
                substantive = False
        if require_ledger and not substantive:
            continue
        candidates.append((item, resolved_ledger, substantive))

    if not candidates:
        return None

    def rank(candidate):
        item = candidate[0]
        step = item.get("lastStepIndex", -1)
        distance = abs(step - fork_point)
        return (distance > 10, bool(item.get("isForked")), distance, step > fork_point)

    candidates.sort(key=rank)
    if len(candidates) > 1 and not candidates[0][0].get("isForked"):
        near = [c for c in candidates if not c[0].get("isForked") and abs(rank(c)[2] - rank(candidates[0])[2]) <= 1]
        if len(near) > 1:
            before = [c for c in near if c[0]["lastStepIndex"] <= fork_point]
            if len(before) != 1:
                return None
            newer = _parse_iso_dt(before[0][0].get("updatedAt"))
            others = [_parse_iso_dt(c[0].get("updatedAt")) for c in near if c is not before[0]]
            if newer is None or any(stamp is None or stamp >= newer for stamp in others):
                return None
            candidates[0] = before[0]

    best_item, best_ledger, best_substantive = candidates[0]
    enriched = dict(best_item)
    if best_ledger is not None and best_substantive:
        enriched["ledgerPath"] = str(best_ledger)
        enriched["hasLedger"] = True
    else:
        enriched["ledgerPath"] = ""
        enriched["hasLedger"] = False
    return enriched


def copy_ledger_on_fork(src_ledger: Path, dst_ledger: Path, parent_id: str) -> str:
    raw = src_ledger.read_text(encoding="utf-8-sig")
    body = INHERITED_LINE_RE.sub("", raw).lstrip("\r\n")
    marker = f"<!-- context-anchor: inherited_from={parent_id} -->\n"
    new_text = marker + body
    _, errors = copy_memories_dir(src_ledger, dst_ledger)
    if errors:
        raise OSError("\n".join(errors))
    atomic_write_text(dst_ledger, new_text)
    return new_text


def resolve_ledger_paths(artifact_dir: str | Path | None, workspace_paths: Any) -> dict[str, Path | None]:
    project_ledger: Path | None = None
    if isinstance(workspace_paths, list) and len(_workspace_roots(workspace_paths)) == 1:
        for item in workspace_paths:
            if isinstance(item, str) and item.strip():
                project_ledger = Path(item.strip()).expanduser().absolute() / ".agents" / "context-anchor" / "memory_ledger.md"
                break

    session_ledger: Path | None = None
    if artifact_dir:
        art_str = str(artifact_dir).strip()
        if art_str:
            session_ledger = Path(art_str).expanduser().absolute() / "memory_ledger.md"

    return {"project": project_ledger, "session": session_ledger}


def ledger_destination(paths: dict[str, Path | None]) -> Path | None:
    project = paths["project"]
    return project if project and project.is_file() else paths["session"]


@dataclass
class HookContext:
    payload: dict[str, Any]
    config: dict[str, Any]
    data_dir: Path
    conversation_id: str
    state: dict[str, Any]
    transcript: dict[str, Any]
    local_turn: int
    workspace_key: str
    ws_mem_dir: Path | None
    project: Path | None
    session: Path | None
    forked: bool

    @property
    def turn(self) -> int:
        return self.local_turn + int(self.state.get("inherited_base_turns") or 0)

    def _write_counts(self) -> tuple[int, int]:
        if self.state.get("observed_write_turn") != self.turn:
            return 0, 0
        # Older state recorded only the total. Treat it as already consumed transcript evidence.
        if "post_write_count" not in self.state and "fallback_write_count" not in self.state:
            return 0, self.state.get("observed_write_count", 0)
        return self.state.get("post_write_count", 0), self.state.get("fallback_write_count", 0)

    @property
    def write_count_floor(self) -> int:
        return sum(self._write_counts())

    def record_writes(self, *, post: int = 0, fallback: int = 0) -> None:
        """Keep post notifications separate from writes seen only by PreInvocation."""
        posted, inferred = self._write_counts()
        posted += post
        inferred += fallback
        self.state.update(observed_write_turn=self.turn, observed_write_count=posted + inferred,
                          post_write_count=posted, fallback_write_count=inferred)

    def active(self) -> tuple[Path | None, str]:
        if self.project and self.project.is_file():
            return self.project, "project"
        if self.session and self.session.is_file():
            return self.session, "session"
        return None, "inactive"


def register_ledger(ctx: HookContext, ledger: Path | None, enabled: bool) -> None:
    info = ctx.transcript
    update_registry(ctx.data_dir, {
        "conversationId": ctx.conversation_id, "workspaceKey": ctx.workspace_key,
        "artifactDir": str(ctx.session.parent) if ctx.session else "",
        "ledgerPath": str(ledger) if enabled else "",
        "hasLedger": enabled,
        "firstStepIndex": info["first_step_index"] or 0, "isForked": ctx.forked,
        "lastStepIndex": max(info["max_step_index"], int(ctx.payload.get("initialNumSteps") or 0)),
        "userTurns": ctx.turn, "updatedAt": datetime.now(timezone.utc).isoformat(),
    }, ctx.config["registry_max_entries"])


def _indexed_turn(state: dict, info: dict, payload: dict, pre: bool, steps: int) -> int:
    """Count the union of observed USER_INPUT steps and announced, unflushed requests.

    A row arriving late is evidence about its own step. It cannot consume a
    newer request, even when several requests are missing or have identical text.
    Receipt markers use user ordinals, so move them with their original step.
    """
    rows = {i: text.strip() for i, text in info["requests"]}
    last = max(rows, default=-1)
    latest = rows.get(last, "")
    live = str(payload.get("lastUserInput") or "").strip()
    inv = int(payload.get("invocationNum") or 0)
    visible = set(rows)
    seen = set(state.get("seen_user_steps", ()))
    pending = set(state.get("pending_user_steps", ()))
    unidentified = set(state.get("unidentified_steps", ())) - visible
    slot = state.get("request_step")
    settled = bool(state.get("request_confirmed"))
    # When upgrading an existing conversation, preserve the old lower bound.
    if "seen_user_steps" not in state:
        floor = int(state.get("fallback_turns") or 0)
        seen.update(sorted(visible)[:int(state.get("transcript_high") or floor)])
        if state.get("live_step") and state.get("live_prompt_hash"):
            slot = state["live_step"] - 1
            settled = True
            if slot not in seen:
                pending.add(slot)
        state["unindexed_count"] = max(0, floor - len(seen | pending))
    offset = state.get("unindexed_count", 0)
    before = sorted(seen | pending)
    frontier = max(state.get("last_observed_step", -1), info["max_step_index"])
    state["last_observed_step"] = frontier
    known = set(state.get("request_fingerprints", ()))
    if state.get("live_prompt_hash"):
        known.add(state["live_prompt_hash"])
    known.update(sha256_text(rows[i]) for i in visible - seen)
    seen.update(visible)
    pending.difference_update(seen)
    explicit = info.get("last_user_explicit", info["ends_with_user_request"])
    # Only a primary callback announces a live step. Extra model/tool
    # invocations can increase initialNumSteps without a new user message.
    target = steps - 1
    if last >= 0 and last <= target <= info["max_step_index"]:
        target = last
    # A fork can include parent-only positions in the host counter. Its
    # explicitly logged user steps take precedence over that offset.
    branch = (info["first_step_index"] or 0) >= 2
    if branch and last >= 0:
        target = last
    # A later invocation can report a step count beyond the last flushed
    # event. The gap might contain a user instruction or just tool activity.
    # Never settle a predecessor while the current step is still unknown.
    horizon = state.get("awaiting_through", -1)
    recovering = horizon >= 0
    # Anchor each not-yet-visible interval to the first notification of its
    # existence. The user row, or even its position, can arrive much later.
    ranges = state.get("unseen_ranges", [])
    received = info.get("received_ns") or time.time_ns()
    if (pre and not branch and inv > 0 and target > info["max_step_index"]
            and (slot is None or target > slot)):
        if not ranges or target > ranges[-1][0]:
            ranges.append([target, received])
        horizon = max(horizon, target)
    held = horizon > info["max_step_index"]
    if held:
        state["awaiting_through"] = horizon
        state["unseen_ranges"] = ranges
    elif pre:
        state.pop("awaiting_through", None)
        state.pop("unseen_ranges", None)
    current_row = explicit and last == target and last >= 0
    announce = pre and steps > 0 and (inv == 0 or (not held and slot is None and last >= 0) or
                                     (current_row and (inv == 1 or slot is not None)))
    advanced = bool(announce and (slot is None or target > slot))
    if advanced:
        if slot is not None and slot not in seen:
            # Even an unresolved blank callback was a separate request once
            # the host announced the next one. Never grant it write access.
            pending.add(slot)
            if not settled:
                unidentified.add(slot)
        slot, settled = target, False
        state["request_started_ns"] = next((start for end, start in ranges if end >= slot), received)

    # A primary, distinct live input is usable before a flush. When an
    # authoritative user row finally arrives it controls the policy, even
    # if the host had reported a different live string for that step.
    if (pre and not held and explicit and slot == last and settled
            and state.get("live_receipt_pending") == slot):
        if sha256_text(latest) != state.get("live_prompt_hash"):
            settled = False
            info["corrected_receipt"] = True
        state.pop("live_receipt_pending", None)

    ready = fresh = False
    if advanced and held and live and slot not in seen:
        # Count the new request even when the missing tail prevents a write.
        pending.add(slot)
        fresh = True
    if pre and not held and slot is not None and not settled and target >= slot:
        current = slot == last and explicit
        completed = current and (recovering or not advanced or bool(before)
                                 or (inv <= 1 and (live or info["ends_with_user_request"])))
        distinct = bool(live and sha256_text(live) not in known)
        primary = inv == 0 and target == slot and live and last < slot
        # A repeated live phrase identifies a slot but is not permission to
        # save it. Only a confirmed current row can disambiguate a repetition.
        if primary and (advanced or distinct):
            fresh = slot not in pending
            pending.add(slot)
        # Even a never-before-seen sentence can belong to an unresolved prior
        # step. Count both slots, but defer mutation until authorship is clear.
        # Once a step has arrived blank, a later live value can be an
        # unseen earlier sentence. It cannot grant writes without its row.
        # A gap *before* this input can hide the very sentence being replayed.
        # An unflushed but already accepted prior slot counts as a known position.
        adjacent = max(frontier, before[-1] if before else -1) >= slot - 1
        immediate = primary and advanced and adjacent and distinct and not unidentified and not recovering
        if completed or immediate:
            text = live if branch and live and inv == 0 else (latest if completed else live)
            if text:
                identity = sha256_text(text)
                state.update(live_prompt_hash=identity, live_step=slot + 1)
                if completed:
                    state.pop("live_receipt_pending", None)
                else:
                    state["live_receipt_pending"] = slot
                known.add(identity)
                info["confirmed_prompt"] = text
                ready = settled = True
                fresh = fresh or (slot not in before and slot in seen)

    after = sorted(seen | pending)
    if before and before != after[:len(before)]:
        positions = {index: ordinal for ordinal, index in enumerate(after, 1)}
        base = offset + int(state.get("inherited_base_turns") or 0)
        for name, value in state.items():
            if name.endswith("_turn") and type(value) is int and 0 < value - base <= len(before):
                state[name] = base + positions[before[value - base - 1]]
    turn = offset + len(after)
    state.update(seen_user_steps=sorted(seen), pending_user_steps=sorted(pending),
                 unidentified_steps=sorted(unidentified),
                 request_step=slot, request_confirmed=settled, request_fingerprints=sorted(known),
                 fallback_turns=turn, pending_turns=len(pending), transcript_high=len(seen))
    waiting = held or (slot is not None and not settled)
    # Waiting is a temporary suspension. Keep the actual user policy bound to
    # its own step so repeated holds cannot turn a writable request read-only
    # (or undo an explicit opt-out) after the checkpoint finally arrives.
    if ready:
        state.pop("suspended_policy", None)
    elif waiting:
        state.setdefault("suspended_policy", [slot, bool(state.get("memory_read_only"))])
        state["memory_read_only"] = True
    elif "suspended_policy" in state and settled and last == slot and explicit:
        previous_slot, read_only = state["suspended_policy"]
        if previous_slot == slot and sha256_text(latest) == state.get("live_prompt_hash"):
            state.pop("suspended_policy")
            state["memory_read_only"] = read_only
    if (not waiting and settled and explicit and last == slot
            and sha256_text(latest) == state.get("live_prompt_hash")):
        info["confirmed_prompt"] = latest
    info.update(fresh_input=fresh, input_ready=ready, awaiting_request=waiting)
    if pending or (seen and last < max(seen)):
        _discard_stale_activity(info)
    return max(1, turn)


def current_live_input(state, value):
    """Drop a proven prior input only when the active request has its own receipt."""
    text = str(value or "").strip()
    if not text or not state.get("request_confirmed") or state.get("suspended_policy"):
        return text
    fingerprint = sha256_text(text)
    if (state.get("request_step") in state.get("seen_user_steps", ())
            and fingerprint != state.get("live_prompt_hash")
            and fingerprint in state.get("request_fingerprints", ())):
        return ""
    return text


def _discard_stale_activity(info):
    info.pop("delivery", None)
    info.update(current_turn_has_ledger_write=False, ledger_write_count=0,
                current_turn_tool_calls=0, current_turn_checkpoint=False)


def logical_turn(state: dict, info: dict, payload: dict, *, pre: bool) -> int:
    steps = int(payload.get("initialNumSteps") or 0)
    if (steps > 0 or "seen_user_steps" in state) and all(
            type(i) is int and i >= 0 for i, _ in info["requests"]):
        return _indexed_turn(state, info, payload, pre, steps)

    # Older hosts do not supply the initial step. Use only row growth and
    # distinguishable primary prompts. Do not infer intent from a rollback.
    rows = info["user_turns"]
    previous = int(state.get("fallback_turns") or len(state.get("seen_prompt_hashes") or []))
    high = int(state.get("transcript_high", min(previous, rows)))
    pending = int(state.get("pending_turns", max(0, previous - high)))
    growth = max(0, rows - high)
    absorbed = min(growth, pending)
    pending -= absorbed
    new_rows = growth - absorbed
    turn = previous + new_rows
    live = str(payload.get("lastUserInput") or "").strip()
    latest = (info["recent_user_inputs"] or [""])[-1].strip()
    invocation = int(payload.get("invocationNum") or 0)
    identity = sha256_text(live or latest)
    # A caller may reset invocationNum after a rollback. Count only observed
    # rows and genuinely distinct live primaries. A zero-row callback affects
    # policy, never the count. A displayed turn number still starts at one.
    known = set(state.get("request_fingerprints", ()))
    if state.get("live_prompt_hash"):
        known.add(state["live_prompt_hash"])
    seen_before = identity in known
    hashes = [sha256_text(text.strip()) for _, text in info["requests"]]
    known.update(hashes)
    primary = bool(pre and invocation == 0 and live and rows >= high and identity not in known)
    if live:
        known.add(identity)
    state["request_fingerprints"] = sorted(known)
    if primary:
        turn += 1
        pending += 1

    # A growing transcript can prove a new request, but the first arrival
    # of a previously unplaced sentence can just be an old prefix catching
    # up. A repeat is fresh only when it has its own additional user row.
    same_row = bool(live and latest == live)
    unplaced = seen_before and identity not in hashes[:high]
    initial = not previous and rows == 1 and not seen_before
    deferred = info.get("unhandled_primary") and rows == high and not pending and same_row
    announced = bool((new_rows or deferred) and invocation == 0 and
                     (same_row or (not live and info["ends_with_user_request"])))
    # Legacy first-row transcript-only compatibility is intentionally narrow.
    secondary = bool(initial and invocation == 1 and info["ends_with_user_request"]
                     and (not live or same_row))
    mid_turn = pre and state.setdefault("legacy_mid_turn", invocation > 0)
    uncertain = bool(pre and not (primary or secondary) and (
        (new_rows and invocation > 0) or (not rows and not previous)))
    ready = bool(pre and (primary or announced or secondary) and not uncertain)
    weak_history = bool(announced and (unplaced or new_rows > 1 or (not live and not initial)))
    if mid_turn and not secondary and identity not in hashes[:high]:
        weak_history = True
    if pre and announced and same_row:
        state["legacy_mid_turn"] = False
    info.update(fresh_input=ready, input_ready=ready, awaiting_request=uncertain,
                legacy_secondary=secondary, legacy_cold_history=weak_history)
    if ready:
        state.update(live_prompt_hash=identity, live_step=0)
    state.update(fallback_turns=turn, transcript_high=max(high, rows), pending_turns=pending)
    if pending or rows < high:
        _discard_stale_activity(info)
    return max(1, turn)


def handle_event(handler, payload, plugin_root=None, data_dir=None, *, pre=False, enabled_by=None):
    received = time.time_ns()
    conv_id = payload.get("conversationId")
    if not isinstance(conv_id, str) or not conv_id.strip():
        return {}
    conv_id = conv_id.strip()
    data_dir = data_dir or get_data_dir()
    cfg = load_config(plugin_root, data_dir)
    if enabled_by and not cfg[enabled_by]:
        return {}
    paths = payload.get("workspacePaths")
    if cfg["skip_subagents"] and payload.get("isSubagent"):
        return {}
    if restricted_context(paths):
        # Do not even open the transcript or the ledger of a protected workspace.
        if not pre:
            return {}
        with file_lock(data_dir / "locks" / (_safe_conv_id(conv_id) + ".lock")):
            state = load_state(data_dir, conv_id)
            if state.get("local_only_notice"):
                return {}
            state["local_only_notice"] = True
            save_state(data_dir, conv_id, state)
        message = "[context-anchor | local-only] 保护目录。仅本地核对，勿保存或转交原文、数据及衍生材料。"
        return {"injectSteps": [{"systemMessage": {"systemMessage": message}}]}
    key = normalize_workspace_key(paths)
    prompt = str(payload.get("lastUserInput") or "").strip()
    with file_lock(data_dir / "locks" / (_safe_conv_id(conv_id) + ".lock")):
        state = load_state(data_dir, conv_id)
        if ambiguous_scope(paths, state) or state.get("scope_conflict"):
            if not pre or state.get("scope_conflict"):
                return {}
            state["scope_conflict"] = True
            save_state(data_dir, conv_id, state)
            message = "[context-anchor | isolated] 工作目录不可用或本次对话的目录集合已改变。记忆读写已暂停，请确认目录后新开对话。"
            return {"injectSteps": [{"systemMessage": {"systemMessage": message}}]}
        ledgers = resolve_ledger_paths(payload.get("artifactDirectoryPath"), paths)
        cwd = payload.get("cwd") or (key if not key.startswith("__") else None)
        transcript = parse_transcript(payload.get("transcriptPath"), active_ledger=ledger_destination(ledgers), cwd=cwd)
        transcript["received_ns"] = received
        local = transcript["user_turns"]
        if cfg["skip_subagents"] and not local and not prompt:
            indexed = pre and payload.get("initialNumSteps")
            if not indexed and (pre or not state.get("foreground")):
                return {}
        state["workspace_key"] = key
        if local or prompt:
            state["foreground"] = True
        steps = int(payload.get("initialNumSteps") or 0)
        observe_early_user_row(state, transcript, pre=pre)
        if transcript.get("behind_observation"):
            save_state(data_dir, conv_id, state)
            return {}
        local = logical_turn(state, transcript, payload, pre=pre)
        observe_refusal(state, transcript, pre=pre)
        if pre and transcript.get("input_ready") and transcript.get("last_user_explicit"):
            state.pop("early_user_row", None)
        forked = bool(payload.get("parentConversationId") or state.get("is_forked") or
                      detect_fork(transcript, steps if "is_forked" not in state else 0))
        state["is_forked"] = forked
        ctx = HookContext(payload, cfg, data_dir, conv_id, state, transcript, local, key,
                          workspace_memories_dir(data_dir, key), ledgers["project"], ledgers["session"], forked)
        result = handler(ctx)
        save_state(data_dir, conv_id, state)
        return result


def hook_main(process_hook, *, fallback=None) -> int:
    try:
        raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
        payload = json.loads(raw)
        result = process_hook(payload) if isinstance(payload, dict) else (fallback or {})
        output = json.dumps(result, ensure_ascii=True)
    except Exception:
        output = json.dumps(fallback or {}, ensure_ascii=True)
        if os.environ.get("CONTEXT_ANCHOR_DEBUG") == "1":
            try:
                directory = get_data_dir()
                directory.mkdir(parents=True, exist_ok=True)
                with (directory / "debug.log").open("a", encoding="utf-8", newline="\n") as stream:
                    stream.write(traceback.format_exc() + "\n")
            except OSError:
                pass
    sys.stdout.write(output + "\n")
    return 0
