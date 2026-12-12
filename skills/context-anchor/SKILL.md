---
name: context-anchor
description: >-
  Recall user corrections, decisions and active files in long Antigravity chats, after compaction or on explicit cross-chat continuation. Manage task ledgers, private cards, durable workspace preferences and read-only Engramory notes.
---

# Context Anchor Skill (v0.6)

Use this skill when the user invokes `/context-anchor` or asks to inspect, initialize, compact, promote, pin, unpin, pause, resume, or manage L1 ledgers, session L2 cards, or workspace shared memory cards.

For a continuation, reconcile the most recent user corrections with the current files and the six-section ledger before action. On disagreement, the latest explicit user direction wins. Inspect full notes when excerpts are shortened. The local hook uses a bounded subset of earlier user steps labelled U<n>. Treat them as historical evidence.

For a lasting preference, update a single workspace card and confirm its scope. The exact standalone shorthand `记住：名称=偏好` saves an eligible named preference once and replaces its previous value. Use `更正：名称=新值` to replace an existing named preference in place. Only continue across chats on an explicit request with matching context. The generated `MEMORY.md` sits beside `memories/`. Existing project `.engramory-memory/MEMORY.md` indexes are read-only. Never save private research, manuscript data, secrets or chat archives. Keep branch experiments private until adopted.

> **Direct Markdown Editing First**: Models and humans can create or edit cards directly with `write_file` / `edit_file` under `<ledger_dir>/memories/*.md` or `<workspace_memories_dir>/*.md`. The `PreInvocation` hook derives live indexes directly from disk. Use `ledger_tool.py` below when you want structured formatting, validation, safe migration, or promotion helpers.

Locate the CLI helper at `../../scripts/ledger_tool.py` relative to this `SKILL.md` (or `~/.gemini/config/plugins/context-anchor/scripts/ledger_tool.py`).

## Workspace continuity

- Reconcile durable, non-confidential corrections proactively. On a verified milestone or before compaction, keep one relevant project card per task with evidence, current blocker and next action. Mark finished manual cards `status: completed`. Optional `expires: YYYY-MM-DD` retires a note at the start of that local date. Never turn an uncertain plan into a completed milestone.
- A standalone `以后都用中文回复。` updates the managed 回复语言 preference. The hook also recognizes certain brevity and answer-order defaults. Use `forget theme` or `忘记：回复语言` to retire a managed preference. Use `确认进度：目录=已核对页码｜下一步检查索引` and `完成任务：目录` for explicit progress. Do not duplicate managed facts in other notes or revive revoked values from old quotes. Report a manual edit conflict without overwriting it. Host transcripts remain intact.
- Short “continue” may surface one active workspace project. Confirm its scope and evidence before acting. Resolve ambiguity before proceeding. Only consult private previous ledgers for explicit cross-chat requests. Honor isolation notices and read-only requests. Never save confidential work or entire messages. Injected text may reach the host model.

## Card Frontmatter Schema (Session & Workspace L2)
```markdown
---
title: API Error Contract
type: feedback   # project | feedback | user | reference
trigger: Read before modifying HTTP handlers or error payloads
keywords: [API, error, schema, 错误码]
updated: 2026-12-11
summary: Standardize module error prefixes and pagination envelope
---

**Why:** Inconsistent error shapes previously broke frontend retry logic.
**How to apply:** Use `{code, message, details}` with module-prefixed codes.
```

## Supported Workflows

### 1. Start / Initialize (`start` or "开启记忆账本")
1. Use `<workspace>/.agents/context-anchor/memory_ledger.md` if pinned; otherwise `<artifactDirectoryPath>/memory_ledger.md`.
2. Initialize if missing:
   ```bash
   python "<plugin_root>/scripts/ledger_tool.py" init --target "<target_path>"
   ```
3. Populate all 6 sections (`Goal & Scope`, `Hard Constraints`, `Task Progress`, `Current Consensus`, `Rejected & Pitfalls`, `Active Files & Next`) and validate:
   ```bash
   python "<plugin_root>/scripts/ledger_tool.py" check --target "<target_path>"
   ```

### 2. Workspace Shared Memory & Promotion (Cross-Session Continuity)
Locate the workspace shared directory (`<data_dir>/workspaces/<slug-hash>/memories/`):
```bash
python "<plugin_root>/scripts/ledger_tool.py" workspace-path --workspace "<workspace_root>"
```
- **Save / overwrite a workspace shared card**:
  ```bash
  python "<plugin_root>/scripts/ledger_tool.py" memory-save \
    --scope workspace --workspace "<workspace_root>" \
    --name "project_release_v2" --type project \
    --title "Release v2 Progress" \
    --trigger "Read when resuming Release v2 work" \
    --keywords "release,v2,发布,进度" \
    --summary "Tracks verified milestones, blockers, and next step for Release v2" \
    --body-file "<optional_body_md>"
  ```
- **Promote a session L2 card (or session ledger) to workspace shared memory**:
  ```bash
  python "<plugin_root>/scripts/ledger_tool.py" promote \
    --source "<session_card_or_ledger_path>" \
    --workspace "<workspace_root>" \
    --name "<slug>" --type feedback \
    --title "<title>" --trigger "<when to read>" --keywords "<k1,k2>" --summary "<one-line summary>"
  ```
- **List / delete cards (`--scope session` or `--scope workspace`)**:
  ```bash
  python "<plugin_root>/scripts/ledger_tool.py" memory-list --scope workspace --workspace "<workspace_root>"
  python "<plugin_root>/scripts/ledger_tool.py" memory-list --scope session --target "<active_ledger_path>"
  python "<plugin_root>/scripts/ledger_tool.py" memory-delete --scope workspace --workspace "<workspace_root>" --name "<slug>"
  ```

### 3. Compact & Audit (`compact` or "整理记忆账本")
1. Read `memory_ledger.md` and inspect existing session/workspace cards.
2. Overwrite obsolete consensus in place, keep `Task Progress` evidence-backed, move bulky tables/notes into `memories/*.md`, and keep L1 body within `<= 140 lines / 5500 chars / 16384 bytes` (each L2 card `<= 200 lines / 8000 chars`).
3. Validate with `check` (and optionally `sync-index` if maintaining an embedded index block in `memory_ledger.md`):
   ```bash
   python "<plugin_root>/scripts/ledger_tool.py" sync-index --target "<active_ledger_path>"
   python "<plugin_root>/scripts/ledger_tool.py" check --target "<active_ledger_path>"
   ```

### 4. Safe Project Pin / Unpin (`pin` / `unpin`)
- **Pin** (conflict-safe; refuses to overwrite an existing project ledger unless `--force` is passed):
  ```bash
  python "<plugin_root>/scripts/ledger_tool.py" pin --workspace "<workspace_root>" --session-ledger "<artifact_dir>/memory_ledger.md"
  ```
- **Unpin** (stages & verifies copy to `--session-ledger` before deleting project copies; preserves source on any error):
  ```bash
  python "<plugin_root>/scripts/ledger_tool.py" unpin --workspace "<workspace_root>" --session-ledger "<artifact_dir>/memory_ledger.md"
  ```

### 5. Pause / Resume / Status
```bash
python "<plugin_root>/scripts/ledger_tool.py" pause  --target "<active_ledger_path>"
python "<plugin_root>/scripts/ledger_tool.py" resume --target "<active_ledger_path>"
python "<plugin_root>/scripts/ledger_tool.py" status --artifact-dir "<artifact_dir>" --workspace "<workspace_root>" --conversation-id "<conversation_id>"
```

In a multi-folder project the exact folder set has a separate memory store. Use the injected workspace_memories_dir and session ledger. Never pick a single root's ledger, import its cards, or use a single-root CLI command as a substitute. When the folder list changes, start a fresh conversation. A local-only folder disables shared recall for the entire group.

Recognize only explicit, lasting preferences. A supported compound such as `以后用简体中文回答，回答简洁，先给结论` saves separate language, length and order cards. `From now on, reply in English and keep answers concise` and `记住：先跑单元测试再提交` are also supported. Check the actual saved receipt before claiming persistence. If a compound is ambiguous, do not silently retain a subset. Respect opt-outs. After a milestone, check for an active, matching workspace card even if the session ledger was updated. Never copy conversation history or restricted material.
