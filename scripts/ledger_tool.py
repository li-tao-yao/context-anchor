"""CLI management helper for Context Anchor L1 ledgers and L2 topic memories."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from continuity import project_status  # noqa: E402
from common import (  # noqa: E402
    CARD_TYPES,
    DEFAULT_LEDGER_TEMPLATE,
    PAUSED_RE,
    PRIVATE,
    RetryingTemporaryDirectory,
    retry_directory_cleanup,
    has_private_content,
    restricted_workspace,
    apply_l2_index_to_text,
    file_lock,
    is_template_only,
    normalize_workspace_key,
    parse_memory_card,
    scan_memories_dir,
    sha256_text,
    strip_l2_index,
    touch_workspace,
    valid_keyword,
    workspace_memories_dir,
    REQUIRED_SECTION_KEYWORDS,
    atomic_write_text,
    copy_memories_dir,
    format_memory_card,
    get_data_dir,
    get_plugin_root,
    is_l2_index_in_sync,
    is_paused,
    load_config,
    load_state,
    measure_ledger_metrics,
    memory_card_paths,
    resolve_ledger_paths,
    resolve_memories_dir,
    sanitize_memory_slug,
    scan_l2_memories,
    sync_l2_index,
)

PAUSED_MARKER = "<!-- context-anchor: paused -->"


def cmd_init(args: argparse.Namespace) -> int:
    target = Path(args.target).expanduser()
    if target.exists() and not args.force:
        print(json.dumps({"status": "exists", "path": str(target)}, ensure_ascii=True))
        return 0
    atomic_write_text(target, DEFAULT_LEDGER_TEMPLATE)
    print(json.dumps({"status": "created", "path": str(target)}, ensure_ascii=True))
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    target = Path(args.target).expanduser()
    if not target.is_file():
        print(json.dumps({"status": "missing", "path": str(target)}, ensure_ascii=True))
        return 2

    cfg = load_config(get_plugin_root(), get_data_dir())
    max_lines = int(args.max_lines or cfg["max_lines"])
    max_chars = int(args.max_chars or cfg["max_chars"])
    max_bytes = int(args.max_bytes or cfg["max_bytes"])
    max_l2 = int(cfg["l2_index_max_entries"])

    text = target.read_text(encoding="utf-8-sig")
    metrics = measure_ledger_metrics(text)
    lowered = "\n".join(re.findall(r"^##\s+(.+)$", strip_l2_index(text), re.M)).lower()
    missing_sections = [kw for kw in REQUIRED_SECTION_KEYWORDS if kw not in lowered]
    l2_cards = scan_l2_memories(target)
    l2_in_sync = apply_l2_index_to_text(text, l2_cards, max_l2, cfg["max_index_chars"]) == text
    oversize = [c["path"] for c in l2_cards if c["lines"] > cfg["l2_card_max_lines"]
                or c["chars"] > cfg["l2_card_max_chars"]]
    template = is_template_only(text)

    over_lines = metrics["lines"] > max_lines
    over_chars = metrics["chars"] > max_chars
    over_bytes = metrics["bytes"] > max_bytes
    warn = over_lines or over_chars or over_bytes or bool(missing_sections) or not l2_in_sync or template or bool(oversize)

    report = {
        "status": "warn" if warn else "ok",
        "path": str(target),
        "lines": metrics["lines"],
        "max_lines": max_lines,
        "chars": metrics["chars"],
        "max_chars": max_chars,
        "bytes": metrics["bytes"],
        "max_bytes": max_bytes,
        "paused": is_paused(text),
        "missing_sections": missing_sections,
        "template_only": template,
        "oversize_l2_cards": oversize,
        "l2_count": len(l2_cards),
        "l2_index_in_sync": l2_in_sync,
    }
    print(json.dumps(report, ensure_ascii=True))
    return 1 if warn else 0


def report(status: str, code: int = 0, **fields) -> int:
    print(json.dumps(dict(status=status, **fields), ensure_ascii=True))
    return code


def migrate_ledger(src: Path, dst: Path) -> tuple[list[Path], list[str]]:
    """Stage and verify the complete bundle. Publish the active ledger last."""
    src, dst = src.resolve(), dst.resolve()
    src_dir, dst_dir = resolve_memories_dir(src).resolve(), resolve_memories_dir(dst).resolve()
    if src_dir == dst_dir or dst.is_relative_to(src_dir) or src.is_relative_to(dst_dir):
        return [], ["Session and project memory locations overlap"]
    dst.parent.mkdir(parents=True, exist_ok=True)
    with RetryingTemporaryDirectory(dir=dst.parent) as tmp:
        stage = Path(tmp)
        staged = stage / "memory_ledger.md"
        atomic_write_text(staged, src.read_text(encoding="utf-8-sig"))
        _, errors = copy_memories_dir(src, staged)
        sources = memory_card_paths(src_dir)
        pairs = [(s, stage / "memories" / s.name, dst_dir / s.name) for s in sources]
        pairs.append((src, staged, dst))
        if errors:
            return [], errors
        backups = {}
        published = []
        try:
            for source, candidate, target in pairs:
                if not candidate.is_file() or source.read_text(encoding="utf-8-sig") != candidate.read_text(encoding="utf-8"):
                    raise OSError(f"Staged copy mismatch: {source}")
                if target.resolve().is_relative_to(src_dir) or target.resolve() == src:
                    raise OSError(f"Destination overlaps source: {target}")
                if target.exists():
                    backup = stage / f"backup-{len(backups)}"
                    shutil.copyfile(target, backup)
                    backups[target] = backup
            for source, candidate, target in pairs:
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(candidate, target)
                published.append(target)
            for source, _, target in pairs:
                if not target.is_file() or source.read_text(encoding="utf-8-sig") != target.read_text(encoding="utf-8"):
                    raise OSError(f"Destination copy mismatch: {target}")
        except (OSError, UnicodeError) as exc:
            for target in reversed(published):
                if target in backups:
                    os.replace(backups[target], target)
                else:
                    target.unlink()
            return [], [str(exc)]
    return sources, []


def project_lock(workspace: str):
    key = normalize_workspace_key([workspace])
    return file_lock(get_data_dir() / "locks" / ("pin-" + sha256_text(key) + ".lock"))


def cmd_pin(args: argparse.Namespace) -> int:
    project = resolve_ledger_paths(None, [args.workspace])["project"]
    with project_lock(args.workspace):
        if project.is_file() and not args.force:
            if args.session_ledger:
                return report("conflict", 1, path=str(project))
            return report("exists", path=str(project))
        cards = []
        if args.session_ledger:
            cards, errors = migrate_ledger(Path(args.session_ledger).expanduser(), project)
            if errors:
                return report("error", 2, errors=errors)
        else:
            atomic_write_text(project, DEFAULT_LEDGER_TEMPLATE)
        return report("pinned", path=str(project), memories_copied=len(cards))


def cmd_unpin(args: argparse.Namespace) -> int:
    project = resolve_ledger_paths(None, [args.workspace])["project"]
    with project_lock(args.workspace):
        if not project.is_file():
            return report("not_pinned", path=str(project))
        if not args.session_ledger:
            return report("error", 2, reason="Supply --session-ledger to receive the pinned memory.")
        cards, errors = migrate_ledger(project, Path(args.session_ledger).expanduser())
        if errors:
            return report("error", 2, errors=errors)
        for card in cards:
            card.unlink()
        directory = resolve_memories_dir(project)
        if directory.is_dir() and not any(directory.iterdir()):
            retry_directory_cleanup(directory.rmdir)
        project.unlink()
        return report("unpinned", removed=str(project), memories_copied_back=len(cards))


def cmd_pause(args: argparse.Namespace) -> int:
    target = Path(args.target).expanduser()
    if not target.is_file():
        print(json.dumps({"status": "missing", "path": str(target)}, ensure_ascii=True))
        return 2
    text = target.read_text(encoding="utf-8-sig")
    if is_paused(text):
        print(json.dumps({"status": "already_paused", "path": str(target)}, ensure_ascii=True))
        return 0
    updated = PAUSED_MARKER + "\n" + text
    atomic_write_text(target, updated)
    print(json.dumps({"status": "paused", "path": str(target)}, ensure_ascii=True))
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    target = Path(args.target).expanduser()
    if not target.is_file():
        print(json.dumps({"status": "missing", "path": str(target)}, ensure_ascii=True))
        return 2
    text = target.read_text(encoding="utf-8-sig")
    atomic_write_text(target, PAUSED_RE.sub("", text))

    print(json.dumps({"status": "resumed", "path": str(target)}, ensure_ascii=True))
    return 0


def cmd_sync_index(args: argparse.Namespace) -> int:
    target = Path(args.target).expanduser()
    if not target.is_file():
        print(json.dumps({"status": "missing", "path": str(target)}, ensure_ascii=True))
        return 2
    cfg = load_config(get_plugin_root(), get_data_dir())
    max_entries = int(args.max_entries or cfg["l2_index_max_entries"])
    res = sync_l2_index(target, max_entries, cfg["max_index_chars"])
    res["status"] = "synced"
    print(json.dumps(res, ensure_ascii=True))
    return 0


def card_location(args):
    if args.scope is None:
        args.scope = "workspace" if args.workspace else "session"
    if args.scope == "workspace":
        if not args.workspace:
            raise ValueError("--workspace is required for workspace memory")
        key = normalize_workspace_key([args.workspace])
        return None, workspace_memories_dir(get_data_dir(), key), key
    if not args.target:
        raise ValueError("--target is required for session memory")
    ledger = Path(args.target).expanduser()
    return ledger, resolve_memories_dir(ledger), None


def refresh_cards(ledger, directory, key):
    if ledger:
        cfg = load_config(data_dir=get_data_dir())
        return sync_l2_index(ledger, cfg["l2_index_max_entries"], cfg["max_index_chars"])["l2_count"]
    touch_workspace(directory, key)
    return len(scan_memories_dir(directory))


def cmd_memory_save(args: argparse.Namespace) -> int:
    ledger, directory, key = card_location(args)
    if restricted_workspace(key or str(directory)):
        return report("local_only", 2, reason="This workspace excludes durable memory.")
    source = {}
    input_file = args.source if args.command == "promote" else args.body_file
    if input_file and restricted_workspace(input_file):
        return report("local_only", 2, reason="This source excludes durable memory.")
    if args.command == "promote":
        source = parse_memory_card(Path(args.source).expanduser(), include_body=True)
        if source["sensitive"]:
            return report("private_content", 2, reason="Do not promote a sensitive card.")
        body = strip_l2_index(source["body"])
    elif args.body_file:
        body = Path(args.body_file).expanduser().read_text(encoding="utf-8-sig")
    else:
        body = args.body or ""
    keywords = source.get("keywords", []) if args.keywords is None else [
        k.strip() for k in re.split(r"[,，;；]", args.keywords) if k.strip()
    ]
    slug = sanitize_memory_slug(args.name)
    path = directory / (slug + ".md")
    summary = source.get("summary", "")
    # A summary inferred from a standalone policy in the body would no longer
    # be standalone in front matter. Let the destination infer it again.
    if PRIVATE.search(summary) and not has_private_content(summary):
        summary = ""
    card = format_memory_card(args.title or source.get("title") or slug, body,
                              args.trigger or source.get("trigger", ""),
                              [k for k in keywords if valid_keyword(k)],
                              args.summary or summary,
                              args.updated or source.get("updated", ""),
                              args.type or source.get("type", "reference"))
    if PRIVATE.search(args.name) or PRIVATE.search(slug) or has_private_content(card):
        return report("private_content", 2, reason="Do not store confidential information in memory.")
    if ledger and not ledger.is_file():
        atomic_write_text(ledger, DEFAULT_LEDGER_TEMPLATE)
    atomic_write_text(path, card)
    count = refresh_cards(ledger, directory, key)
    status = "promoted" if args.command == "promote" else "saved"
    return report(status, scope=args.scope, memory_path=str(path), rel_path=f"memories/{path.name}",
                  l2_count=count, index_synced=bool(ledger), ignored_keywords=[k for k in keywords if not valid_keyword(k)])


def cmd_memory_list(args: argparse.Namespace) -> int:
    ledger, directory, _ = card_location(args)
    if ledger and not ledger.is_file():
        return report("missing", 2, path=str(ledger))
    cards = scan_memories_dir(directory)
    cfg = load_config(data_dir=get_data_dir())
    synced = is_l2_index_in_sync(ledger, cfg["l2_index_max_entries"], cfg["max_index_chars"]) if ledger else None
    if args.type:
        cards = [c for c in cards if c["type"] == args.type]
    return report("ok", scope=args.scope, ledger_path=str(ledger) if ledger else None, memories_dir=str(directory),
                  l2_count=len(cards), l2_index_in_sync=synced, memories=cards)


def cmd_memory_delete(args: argparse.Namespace) -> int:
    ledger, directory, key = card_location(args)
    path = directory / (sanitize_memory_slug(args.name) + ".md")
    if ledger and not ledger.is_file():
        return report("missing", 2, path=str(ledger))
    if not path.is_file() or (args.type and parse_memory_card(path)["type"] != args.type):
        return report("not_found", 2, memory_path=str(path))
    path.unlink()
    return report("deleted", scope=args.scope, removed=str(path), l2_count=refresh_cards(ledger, directory, key),
                  index_synced=bool(ledger))


def workspace_status(workspace):
    key = normalize_workspace_key([workspace])
    directory = workspace_memories_dir(get_data_dir(), key)
    projects = project_status(directory) if directory and not restricted_workspace(key) else {}
    return {**projects, "workspace_memories_dir": str(directory) if directory else None,
            "workspace_index": str(directory.parent / "MEMORY.md") if directory else None,
            "workspace_l2_count": len(scan_memories_dir(directory))}


def cmd_status(args: argparse.Namespace) -> int:
    workspace_paths = [args.workspace] if args.workspace else []
    paths = resolve_ledger_paths(args.artifact_dir, workspace_paths)
    project_ledger = paths["project"]
    session_ledger = paths["session"]

    active_path: Path | None = None
    mode = "inactive"
    if project_ledger is not None and project_ledger.is_file():
        active_path = project_ledger
        mode = "project"
    elif session_ledger is not None and session_ledger.is_file():
        active_path = session_ledger
        mode = "session"

    result: dict[str, Any] = {
        **workspace_status(args.workspace),
        "mode": mode,
        "active_path": str(active_path) if active_path else None,
        "project_path": str(project_ledger) if project_ledger else None,
        "session_path": str(session_ledger) if session_ledger else None,
    }

    if active_path is not None:
        cfg = load_config(get_plugin_root(), get_data_dir())
        text = active_path.read_text(encoding="utf-8-sig")
        metrics = measure_ledger_metrics(text)
        cards = scan_l2_memories(active_path)
        result["lines"] = metrics["lines"]
        result["chars"] = metrics["chars"]
        result["bytes"] = metrics["bytes"]
        result["paused"] = is_paused(text)
        result["l2_dir"] = str(resolve_memories_dir(active_path))
        result["l2_count"] = len(cards)
        result["l2_files"] = [c["rel_path"] for c in cards]
        result["l2_index_in_sync"] = is_l2_index_in_sync(
            active_path,
            max_entries=int(cfg["l2_index_max_entries"]), max_chars=cfg["max_index_chars"],
        )

    if args.conversation_id:
        state = load_state(get_data_dir(), args.conversation_id)
        if state:
            result["state"] = {
                "last_injected_turn": state.get("last_injected_turn"),
                "last_auto_detect_turn": state.get("last_auto_detect_turn"),
                "last_l2_hint_turn": state.get("last_l2_hint_turn"),
                "inherited_from": state.get("inherited_from"),
                "inherited_base_turns": state.get("inherited_base_turns"),
            }

    print(json.dumps(result, ensure_ascii=True, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Context Anchor ledger and L2 memory management tool.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Create a new ledger from template.")
    p_init.add_argument("--target", required=True, help="Target ledger markdown path.")
    p_init.add_argument("--force", action="store_true", help="Overwrite if already exists.")
    p_init.set_defaults(func=cmd_init)

    p_check = sub.add_parser("check", help="Validate ledger size, required sections, and L2 index sync.")
    p_check.add_argument("--target", required=True, help="Target ledger markdown path.")
    p_check.add_argument("--max-lines", type=int, default=0, help="Override max line count.")
    p_check.add_argument("--max-chars", type=int, default=0, help="Override max character count.")
    p_check.add_argument("--max-bytes", type=int, default=0, help="Override max byte count.")
    p_check.set_defaults(func=cmd_check)

    p_pin = sub.add_parser("pin", help="Pin ledger (and memories/) into workspace .agents/context-anchor/.")
    p_pin.add_argument("--workspace", required=True, help="Workspace directory.")
    p_pin.add_argument("--session-ledger", default="", help="Optional existing session ledger to copy.")
    p_pin.add_argument("--force", action="store_true", help="Replace an existing project ledger.")
    p_pin.set_defaults(func=cmd_pin)

    p_unpin = sub.add_parser("unpin", help="Unpin workspace ledger (and memories/).")
    p_unpin.add_argument("--workspace", required=True, help="Workspace directory.")
    p_unpin.add_argument("--session-ledger", default="", help="Session ledger destination for a pinned bundle.")
    p_unpin.set_defaults(func=cmd_unpin)

    p_pause = sub.add_parser("pause", help="Pause Context Anchor injections for a ledger.")
    p_pause.add_argument("--target", required=True, help="Target ledger markdown path.")
    p_pause.set_defaults(func=cmd_pause)

    p_resume = sub.add_parser("resume", help="Resume Context Anchor injections for a ledger.")
    p_resume.add_argument("--target", required=True, help="Target ledger markdown path.")
    p_resume.set_defaults(func=cmd_resume)

    p_sync = sub.add_parser("sync-index", help="Regenerate the L2 memory index table inside memory_ledger.md.")
    p_sync.add_argument("--target", required=True, help="Target ledger markdown path.")
    p_sync.add_argument("--max-entries", type=int, default=0, help="Override max L2 index entries.")
    p_sync.set_defaults(func=cmd_sync_index)

    save = sub.add_parser("memory-save", help="Write a Markdown memory card.")
    listing = sub.add_parser("memory-list", help="List memory cards in the selected scope.")
    delete = sub.add_parser("memory-delete", help="Remove a selected card.")
    promote = sub.add_parser("promote", help="Copy a session card or ledger into workspace memory.")
    for command in (save, listing, delete):
        command.add_argument("--scope", choices=("session", "workspace"))
        command.add_argument("--workspace", help="Workspace directory for shared memory.")
        command.add_argument("--target", help="Session L1 ledger path.")
    promote.add_argument("--workspace", required=True)
    promote.add_argument("--source", required=True, help="Source Markdown card or ledger.")
    promote.set_defaults(scope="workspace")
    for command in (save, listing, delete, promote):
        command.add_argument("--type", choices=CARD_TYPES)
    for command in (save, delete, promote):
        command.add_argument("--name", required=True, help="Card filename or slug.")
    for command in (save, promote):
        command.add_argument("--title")
        command.add_argument("--trigger")
        command.add_argument("--keywords", help="Comma-separated recall keywords.")
        command.add_argument("--summary")
        command.add_argument("--updated", help="YYYY-MM-DD date.")
        command.set_defaults(func=cmd_memory_save)
    save.add_argument("--body")
    save.add_argument("--body-file")
    listing.set_defaults(func=cmd_memory_list)
    delete.set_defaults(func=cmd_memory_delete)
    path = sub.add_parser("workspace-path", help="Locate durable workspace memories.")
    path.add_argument("--workspace", required=True)
    path.set_defaults(func=lambda args: report("ok", **workspace_status(args.workspace)))

    p_status = sub.add_parser("status", help="Inspect current ledger, L2 memories, and state.")
    p_status.add_argument("--artifact-dir", default="", help="Conversation artifact directory.")
    p_status.add_argument("--workspace", default="", help="Workspace directory.")
    p_status.add_argument("--conversation-id", default="", help="Conversation ID.")
    p_status.set_defaults(func=cmd_status)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (OSError, ValueError) as exc:
        return report("error", 2, reason=str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
