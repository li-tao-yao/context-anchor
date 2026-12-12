"""Shared utilities for the Context Anchor Antigravity plugin."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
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
    "auto_start": True,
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
_PRIVATE_MARKERS = (r"秘密|保密|论文|专利|稿件|审稿|未公开|confidential|manuscript|patent|rebuttal|\.env\b|"
                    r"(?:科研|研究|实验|试验|原始|临床)数据|研究材料|科研材料|未发表|研究成果|"
                    r"\b(?:unpublished|(?:research|experimental|clinical) data)\b|"
                    r"private key|密码|口令|密钥|令牌|私钥|(?<![A-Za-z0-9_])(?:sk-[\w-]{12,}|gh[pousr]_)|"
                    + _BEARER_VALUE)
_CREDENTIAL_ASSIGNMENT = (r"(?:(?<![A-Za-z0-9])|(?-i:(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])))"
                          r"(?:password|passwd|cookie|secret|api[_ -]?key|token)"
                          r"""["'`*_]{0,3}\s*[:=：＝]""")
# Preserve the original directory exclusions even when terms like "Cookie policy" are safe in prose.
RESTRICTED_PATH = re.compile(_PRIVATE_MARKERS + r"|password|passwd|cookie|token\s*[:=]|api[_ -]?key", re.I)
PRIVATE = re.compile(_PRIVATE_MARKERS + "|" + _CREDENTIAL_ASSIGNMENT, re.I)


def restricted_workspace(workspace_key: str) -> bool:
    if workspace_key == "__no_workspace__":
        return False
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


def normalize_workspace_key(workspace_paths: Any) -> str:
    if isinstance(workspace_paths, list):
        for item in workspace_paths:
            if isinstance(item, str) and item.strip():
                return os.path.normcase(os.path.abspath(os.path.expanduser(item.strip()))).replace("\\", "/")
    return "__no_workspace__"


def ambiguous_scope(paths, state: dict) -> bool:
    """A single transcript cannot be divided safely between different projects."""
    key = normalize_workspace_key(paths)
    if state.get("local_only_notice") or state.get("workspace_key", key) != key:
        return True
    return isinstance(paths, list) and any(
        normalize_workspace_key([item]) != key for item in paths if isinstance(item, str) and item.strip())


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


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text.replace("\r\n", "\n").replace("\r", "\n"))
        os.replace(tmp_path, path)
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
        "sensitive": bool(PRIVATE.search(text) or PRIVATE.search(path.name)),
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
    table, _ = render_live_index(cards, "session", max_entries, max_chars)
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


def recall_context(prompt: str, transcript: dict[str, Any], ledger_core: str) -> str:
    cues = r"继续|按上轮|接着|下一步|\b(?:continue|proceed|next)\b"
    if not prompt or (len(prompt) > 30 and not re.search(cues, prompt, re.I)):
        return ""
    recent = transcript["recent_user_inputs"]
    if recent and recent[-1].strip() == prompt.strip():
        recent = recent[:-1]
    recent = [s for s in recent if not PRIVATE.search(s)]
    if re.search(cues, prompt, re.I):
        # Repeated short confirmations should not displace the last meaningful topic.
        for _, text in reversed(transcript.get("requests", [])[:-1]):
            if not text or PRIVATE.search(text) or re.fullmatch(
                    r"(?:继续|继续吧|接着|下一步|行|好|好的|可以|确认|就按这个|continue|next|ok|yes)[。！.!]?", text, re.I):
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
                if PRIVATE.search(content) or PRIVATE.search(path.name):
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
    if total_lines == 0 and init_steps >= 3:
        return True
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
def file_lock(path: Path):
    """The OS releases this advisory lock even if the hook process terminates."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        stream.seek(0)
        if os.name == "nt":
            import msvcrt
        else:
            import fcntl
        deadline = time.monotonic() + 2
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
                substantive = bool(text) and not is_template_only(text) and not is_paused(text) and not PRIVATE.search(text)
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
    if isinstance(workspace_paths, list):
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


def handle_event(handler, payload, plugin_root=None, data_dir=None, *, pre=False, enabled_by=None):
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
            message = "[context-anchor | isolated] 多个工作区或会话工作区已变更。此会话暂停记忆读写，请在单个工作区新开对话。"
            return {"injectSteps": [{"systemMessage": {"systemMessage": message}}]}
        ledgers = resolve_ledger_paths(payload.get("artifactDirectoryPath"), paths)
        cwd = payload.get("cwd") or (key if key != "__no_workspace__" else None)
        transcript = parse_transcript(payload.get("transcriptPath"), active_ledger=ledger_destination(ledgers), cwd=cwd)
        local = transcript["user_turns"]
        if cfg["skip_subagents"] and not local and not prompt and pre:
            return {}
        if cfg["skip_subagents"] and not local and not prompt and not state.get("foreground"):
            return {}
        state["workspace_key"] = key
        if local or prompt:
            state["foreground"] = True
        steps = int(payload.get("initialNumSteps") or 0)
        if not local:
            local = int(state.get("fallback_turns") or len(state.get("seen_prompt_hashes") or []))
            if pre and not int(payload.get("invocationNum") or 0):
                digest = sha256_text(prompt)
                if steps > state.get("last_fallback_step", -1) or digest != state.get("last_fallback_prompt_hash"):
                    local += 1
                state.update(last_fallback_step=steps, last_fallback_prompt_hash=digest)
            local = max(1, local)
        state["fallback_turns"] = local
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
