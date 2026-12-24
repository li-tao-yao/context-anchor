<div align="center">

# Context Anchor

**Zero-Dependency Local Working Memory & Cross-Chat Project Continuity for Google Antigravity (v0.9.1)**<br/>
*Keep user-selected baselines, latest drafts, hard constraints, preferences, and next steps intact across chats and compaction.*

[简体中文](README.md) · **English** · [Skill Guide](skills/context-anchor/SKILL.md) · [Memory Protocol](rules/AGENTS.md)

`v0.9.1` · `Python 3.9+` · `Zero Dependencies` · `MIT License`

</div>

---

## Problems Solved

Long-running research manuscripts, presentations, and engineering tasks that span days and multiple Antigravity chats commonly fail in four ways:

1. **Blank-slate new chats**: Opening a fresh conversation loses your chosen baseline file, styling rules, constraints, and next step.
2. **Version drift across iterations**: After iterating from `v1` to `v15`, assistants confuse an experimental trial file with the user-approved baseline.
3. **Compaction amnesia**: After context compaction (`CHECKPOINT`), concrete progress and hard red lines collapse into vague summaries.
4. **Repeated preferences**: Repeating output language, conciseness, or formatting rules every chat wastes time.

**Context Anchor v0.9.1** uses **pure Python standard library + local JSON/Markdown + native Antigravity lifecycle hooks (`PreInvocation`, `PreToolUse`, `PostToolUse`, `Stop`)** to maintain verifiable local continuity without cluttering your Git repositories.

---

## Version 0.9 defaults

The default adaptive mode skips blank ledgers for casual chats and stops periodic replay of unchanged content. Multi-step work, corrections, edits and post-checkpoint continuation can start a ledger. Project snapshots and workspace preferences work independently. Hooks still keep local callback bookkeeping. Use "activation_mode": "eager" for first-turn creation and periodic reminders before invocation. Setting "auto_start": false only turns off automatic ledger creation. Set "project_continuity": false to disable project tracking separately.

At the end of an eligible turn, `Stop` updates the ledger locally and returns `{}`. It never requests another reply or calls an extra model. Section 6 retains up to six recent tool writes, checked file references from replies and pointers to confirmed progress cards. A file reference does not establish approval or a successful test. Current cards remain authoritative for corrections and revocations.

Keep manual notes outside the `context-anchor: receipts` block. Shared project ledgers use a writer lock. Conflicts, altered blocks, busy locks, size limits and memory restrictions suppress automatic updates. After complex decisions, corrections, multiple edits or compaction, one reminder may accompany the very next related user request. It asks for missing reasoning only when supported by evidence. The plugin does not retain an extra copy of the reply.

The legacy `enable_stop_review` option defaults to `true`. Setting it to `false` turns off end-of-turn tracking, ledger updates and follow-up reminders. `PostToolUse` still tracks successful tool writes.

For example, say “帮我接着做课堂汇报，就用讲义_v9.pptx 那版当底稿，配色墨绿，下一步先核对第七页。” Then use “继续上次的课堂汇报” in a new conversation in the same folder set. Ambiguous references require confirmation. These are local parsing rules. Use the explicit forms below for complex instructions.

Ask about a named project directly, for example “上次课堂汇报的核对编号是什么？” Use “撤销核对编号” to withdraw a single field. Unchanged snapshots are suppressed on repeated resumes, while changed files and checkpoints trigger fresh verification. “不要查询历史会话” skips prior chat excerpts and ledger lookup. “不要读取项目记忆” skips plugin recall and capture for that turn.

[Context Anchor Lite for Codex](https://github.com/li-tao-yao/codex-context-anchor) is now an independent plugin. The older adapter remains available for compatibility. The Antigravity installer does not change Codex settings.

## Everyday Usage

### 1. Cross-Chat Project & Version Continuity

Name a project using the Chinese project phrases below. Context Anchor tracks your chosen baseline file with SHA-256 verification up to 16 MiB (size and timestamp above that) separately from newer trial files:

- **Start / update a project**: `项目：轨道讲义。底稿：slides/deck_v9.pptx。目标：讲清曲线半径。配色改为墨绿。下一步：核对第七页图例。`
- **Resume in a brand-new chat** (using the same bound workspace folder set): `继续上次的轨道讲义，先告诉我底稿是哪版、最近做了哪版、配色和下一步是什么。`
- **Safe conditionals**: Conditional remarks such as “if page 7 is too crowded, shrink the legend font” do **not** overwrite confirmed long-term decisions.
- **Explicit baseline confirmation**: `确认以第9版为准` locks version 9 as the baseline while keeping newer edits (`v15`, etc.) tracked separately as recent observed versions.
- **Clean inference & merge**: Writing a versioned file before naming a project only records its version and fingerprint (never turning unrelated chat into project fields), and automatically merges into the named project once you declare it.
- **Close or forget**: `完成项目：<name>` marks a project complete; `忘记项目：<name>` removes only its automatic continuity snapshot while preserving all original files and manual notes.

### 2. Durable Workspace Preferences

Standalone preference statements persist across chats for the exact workspace folder set:

- `From now on, reply in English and keep answers concise.`
- `以后用简体中文回复，回答简洁一点，先给结论。`
- `remember theme=slate` / `记住：配色=墨绿` / `forget theme` / `忘记：配色`
- Opt out for a single turn anytime (e.g. `本轮不要保存记忆`).

### 3. Optional Slash Command & CLI

Use `/context-anchor` (`start`, `compact`, `pin`, `unpin`, `pause`, `resume`, `status`) or `scripts/ledger_tool.py` when you want explicit inspection, compaction, or promotion of session L2 cards into workspace shared memory.

---

## Architecture: Dual-Scope × Dual-Layer Memory

```mermaid
flowchart LR
    U["User Input"] --> P["PreInvocation Hook"]
    P -->|"Project Resume & SHA-256 Baseline Check"| V["projects.json<br/>Baseline · Recent Versions · Constraints · Next"]
    P -->|"Live Disk Scan (Zero Repo Clutter)"| W["Workspace Shared Cards<br/>plugin_data/workspaces/<hash>/memories/*.md"]
    P -->|"On demand / Changes / Compaction"| L1["Session L1 Ledger (6 Sections)<br/>Goal · Hard Constraints · Progress · Consensus · Pitfalls · Next"]
    P -->|"Context-Aware Keyword Recall"| L2["Session L2 Topic Cards<br/>memories/*.md"]
    V & W & L1 & L2 --> A["Antigravity Agent"]
    A -->|"write_file / edit_file"| PT["PostToolUse Hook<br/>Version Capture + Anti-Echo Hash"]
    PT --> V
    A -->|"End of turn"| ST["Stop Hook<br/>Check delivered files silently"]
    ST -->|"Verified deliveries"| V
    ST -->|"Recent files and progress card references"| L1
```

### Key Engineering Properties

- **Zero repo pollution & multi-folder isolation**: Shared workspace memory lives under `~/.gemini/antigravity/plugin_data/context-anchor/workspaces/<slug-hash>/`. Multi-folder workspaces use an isolated store per exact folder set. Existing `.engramory-memory/MEMORY.md` indexes are disabled by default. Enable read-only access explicitly with "read_engramory": true.
- **Decoupled capacity budgets**: L1 body (`≤ 140 lines / 5500 chars / 16 KB`), live index (`≤ 30 entries / 2500 chars`), L2 cards (`≤ 200 lines / 8000 chars`, 0 tokens until recalled), and total per-turn injection (`≤ 9000 chars`) are budgeted independently.
- **Anti-echo & `/btw` fork isolation**: `PostToolUse` hashes self-writes so the ledger is never echoed back in the same turn; `/btw` branches isolate copied memory so experiments never pollute the main thread.

---

## Installation

**Requirement**: **Python 3.9+** (standard library only; zero external dependencies or API costs).

### Windows (PowerShell 7)

```powershell
git clone https://github.com/li-tao-yao/context-anchor.git
cd context-anchor
.\scripts\install.ps1
```

Uninstall with `.\scripts\install.ps1 -Uninstall`.

### macOS / Linux

```bash
git clone https://github.com/li-tao-yao/context-anchor.git
cd context-anchor
chmod +x ./scripts/install.sh
./scripts/install.sh
```

Uninstall with `./scripts/install.sh --uninstall`.

---

## Privacy, Safety & Testing

- **100% local, zero network calls**: Hooks only read/write local files. (Remember that injected prompt context is visible to your selected host model.)
- **Secrets & local-only lock**: Never store credentials or private keys in memory; placing an empty `.codex-bridge-local-only` file in a directory disables memory for that workspace.
- **Fail-Open hooks**: All four hooks exit `0` gracefully on unexpected errors so normal conversations are never blocked.

```bash
# Run full test suite
python -m unittest discover -s tests -v

# Strict Antigravity plugin validation
agy plugin validate --strict .
```

## License

[MIT](LICENSE)
