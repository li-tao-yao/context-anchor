<div align="center">

# Context Anchor

**面向 Google Antigravity 的本地零依赖工作记忆与跨对话项目续接插件（v0.9.1）**<br/>
*Zero-dependency local working memory and cross-chat project continuity plugin for Google Antigravity.*

**简体中文** · [English](README_EN.md) · [技能说明](skills/context-anchor/SKILL.md) · [常驻记忆协议](rules/AGENTS.md)

`v0.9.1` · `Python 3.9+` · `零外部依赖` · `MIT License`

</div>

---

## 解决什么痛点？

在跨越多天、多个对话窗口的长周期科研写作、汇报迭代与工程开发中，AI 助手最容易在四件事上“掉链子”：

1. **新开对话从零开始**：换一个聊天窗口，之前选定的底稿、配色、硬约束和下一步全部清零。
2. **多版本迭代容易串稿**：从 v1 改到 v15 后，模型分不清哪一份是“用户确认的底稿”，哪一份只是中途试做的实验稿。
3. **长对话压缩后失忆**：触发上下文压缩（`CHECKPOINT`）后，关键约束和验证进度被揉成模糊概括，容易重复返工或推翻已定结论。
4. **偏好需要反复嘱咐**：每次都要重复“中文回复、先给结论、保留原图编号”，而重度依赖手工 CLI 命令的记忆工具日常又很难坚持维护。

**Context Anchor v0.9.1** 基于 **纯 Python 标准库 + 本地 JSON / Markdown + Antigravity 原生生命周期 Hook（`PreInvocation` / `PreToolUse` / `PostToolUse` / `Stop`）**，在不往你的项目仓库塞任何垃圾文件的前提下，自动帮你稳稳接住项目版本、长期偏好与会话进度。

---

## 0.9 使用要点

- 除项目名和底稿外，可直接说「色号是 #436A59，核对编号为 QA-308，下一步是核对第七页」。新对话里可问「上次课堂汇报的核对编号是什么？」。同一项目内可用「撤销核对编号」移除单个字段。
- 「不要查询历史会话」保留当前工作区的项目决定，跳过历史原话和其他会话账本。「不要读取项目记忆」会跳过本轮插件召回和记录。宿主自己的对话历史仍由宿主管理。
- 重复的项目续接不再发送相同快照，但仍核对源文件变化。压缩、明确复查、决定改变和文件变动均可重新提供信息。Engramory 旧索引只在显式设置 `read_engramory: true` 时启用。

- 普通聊天无需创建账本。多步骤任务、明确纠正、已有工作区编辑或压缩后的续接需求可以触发建账。插件仍维护必要的本地回调状态。已存在的偏好、匹配的卡片和用户明确要求的历史资料仍可按需提供。
- 已确认的底稿、工作区偏好与会话账本分开管理。未变化的账本不按固定轮数重发。明确要求回查、更新了记录或发生压缩时，可以再次提供必要信息。
- 例如「帮我接着做课堂汇报，就用讲义_v9.pptx 那版当底稿，配色墨绿，下一步先核对第七页。」在同一工作区另开对话说「继续上次的课堂汇报」。说「就用这版」时若缺少明确文件名或版本号，插件会提示核对，保留原有选择。自然语言匹配采用本地规则，遇到复杂表达可用下方的明确写法。
- Codex 用户请使用独立的 [Context Anchor Lite](https://github.com/li-tao-yao/codex-context-anchor)。本仓库 adapters/codex 仅保留早期只读适配器，不会自动安装。

## 日常使用

### 1. 长期项目与多版本续接（v0.9.1 核心能力）

在同一工作区里，用平时说话的方式交代项目名、底稿和要求即可，插件会自动维护 `projects.json` 并核对文件指纹（不超过 16 MiB 用 SHA-256，更大文件仅比较大小和修改时间）：

> **开场立项示例**<br/>
> `你好，项目：超声汇报演练。底稿：课件/交大汇报_v9.md。目标：讲清回波幅值 > 0.5 时的“缺陷判据”。配色改为墨绿。下一步：核对第七页图例。`

> **新开空白对话无缝续接**<br/>
> `你好，继续上次的超声汇报演练，如果第七页图例太挤就把字号改小。先告诉我底稿是哪版、最近做了哪版、配色和下一步是什么。`

| 常用自然中文句式 | 插件自动完成的事 |
| :--- | :--- |
| `项目：名称。底稿：相对路径。目标：…` | 创建或更新项目记录，锁定用户指定底稿并登记文件指纹（保留原件不覆盖） |
| `配色改为墨绿。下一步：核对第七页图例。` | 原地更新字段；后续写出 `*_v15.md` 等新版本时自动登记为“最近观察到的文件”，**与底稿严格分离** |
| `确认以第9版为准。` | 在版本记录中定位第 9 版并切换为指定底稿（若同名多版或缺失会提示先核对） |
| `继续上次的名称` | 跨对话自动注入 `版本续接` 块：准确找回底稿、最近制作版、目标、约束与下一步 |
| `如果……就……`（条件句 / 临时尝试） | **不会误覆盖**已确认的长期决定 |
| `取消约束：原句` | 精确移除该条项目约束 |
| `完成项目：名称` / `忘记项目：名称` | 关闭活动项目 / 仅清除该项目的自动续接快照（保留全部原件、手工卡片与会话记录） |

> **自动推断与正式项目合并**：若你尚未命名项目就先生成了带版本号的文件（如 `交大汇报_v9.md`），插件仅静默登记文件版本与指纹（不会把当轮闲聊误解析为项目字段）；当你后续正式说 `项目：超声汇报演练。底稿：…/交大汇报_v9.md` 时，会自动合并版本历史并清理临时推断条目。

### 2. 跨会话长期偏好与进度卡

对整个工作区都生效的非保密偏好，单独成句即可自动持久化（支持原地更正与撤销）：

| 你说的话 | 生效效果 |
| :--- | :--- |
| `以后用简体中文回复，回答简洁一点，先给结论。` | 自动拆分为“回复语言 / 回复篇幅 / 回复顺序”三张工作区偏好卡 |
| `记住：配色=深青底，银白字` / `更正：配色=墨绿` | 新建或原地更新命名偏好卡 |
| `忘记：配色` / `忘记：回复语言` | 撤销插件自动生成的偏好卡（不删除手工卡片与原件） |
| `确认进度：目录=已核对页码｜下一步检查索引` | 记录或更新已确认进度卡；`完成任务：目录` 可收尾撤销 |
| `本轮不要保存记忆` | 临时跳过本轮自动记忆写入 |

### 3. 可选管理指令（`/context-anchor` 与 CLI）

绝大多数时候无需手动操作；需要显式整理、固定或排查状态时可使用：

- `/context-anchor start`：初始化当前会话的 6 节 L1 账本
- `/context-anchor compact`：压缩整理 L1、将明细下沉到 L2 专题卡并校验体积
- `/context-anchor pin` / `unpin`：安全固定账本到项目 `.agents/context-anchor/` 或校验后迁回会话目录
- `/context-anchor pause` / `resume` / `status`：暂停、恢复或查看记忆状态

---

## 架构概览：双域 × 双层本地记忆

```mermaid
flowchart LR
    U["用户输入"] --> P["PreInvocation Hook"]
    P -->|"项目续接 / 文件指纹校验"| V["项目续接层 projects.json<br/>指定底稿 · 最近版本 · 约束 · 下一步"]
    P -->|"跨会话实时扫描 (零仓库污染)"| W["工作区共享记忆卡<br/>plugin_data/workspaces/<hash>/memories/*.md"]
    P -->|"按需启动 / 内容变化 / 压缩后恢复"| L1["会话 L1 6 节进度账本<br/>目标 · 硬约束 · 进度 · 共识 · 否决 · 下一步"]
    P -->|"上下文关键词按需召回"| L2["会话 L2 专题卡<br/>memories/*.md"]
    V & W & L1 & L2 --> A["Antigravity Agent"]
    A -->|"write_file / edit_file"| PT["PostToolUse Hook<br/>版本追踪 + 自写去回声"]
    PT --> V
    A -->|"回合结束"| ST["Stop Hook<br/>静默核对交付文件"]
    ST -->|"已核实的交付记录"| V
    ST -->|"近期文件与进度卡引用"| L1
```

### 核心工程亮点

- **零仓库污染 + 多目录组合严格隔离**：工作区共享记忆与 `projects.json` 保存在 `~/.gemini/antigravity/plugin_data/context-anchor/workspaces/<slug-hash>/`；多文件夹工作区按目录集合独立隔离，避免不同项目串味；兼容只读读取已有 `.engramory-memory/MEMORY.md`。
- **L1 / 索引 / L2 分离式容量预算**：L1 核心正文（`≤ 140 行 / 5500 字 / 16 KB`）、实时索引（`≤ 30 条 / 2500 字`）、单张 L2 卡片（`≤ 200 行 / 8000 字`，未召回时 0 Token 占用）与单次总注入上限（`≤ 9000 字`）完全解耦。
- **消除同轮写后回声**：`PostToolUse` 记录模型自写哈希，模型刚改完账本不再把全文重复回注；而你在侧栏手动编辑或发生压缩（`CHECKPOINT`）时会立即重新同步。
- **支持科研目录与 `/btw` 隔离继承**：论文、专利、教材、演示文稿与代码均可正常使用；`/btw` 分支对话自动隔离复制父会话记忆而不污染主线。

---

## 环境要求与安装

**环境要求**：**Python 3.9+**（纯标准库，**零第三方包、零数据库、零外部 API 费用**）。

### Windows（PowerShell 7）

```powershell
git clone https://github.com/li-tao-yao/context-anchor.git
cd context-anchor
.\scripts\install.ps1
```

插件将安装至 `C:\Users\<用户名>\.gemini\config\plugins\context-anchor\`。在 Antigravity 左侧 **Customizations → Installed** 确认 **Context Anchor** 已开启即可生效（卸载运行 `.\scripts\install.ps1 -Uninstall`）。

### macOS / Linux

```bash
git clone https://github.com/li-tao-yao/context-anchor.git
cd context-anchor
chmod +x ./scripts/install.sh
./scripts/install.sh
```

> 卸载运行 `./scripts/install.sh --uninstall`。

---

## 可选个性化配置

如需调整节奏或字符预算，可新建 `~/.gemini/antigravity/plugin_data/context-anchor/config.json`（升级插件时自动保留）：

```json
{
  "activation_mode": "adaptive",
  "read_engramory": false,
  "auto_start": true,
  "project_continuity": true,
  "skip_subagents": true,
  "reanchor_every_turns": 4,
  "max_lines": 140,
  "max_chars": 5500,
  "max_injection_chars": 9000,
  "enable_stop_review": true,
  "inherit_on_fork": true
}
```

默认使用 `adaptive`。改成 `eager` 可恢复首轮建账和调用前的周期提醒。`auto_start: false` 只关闭自动建账，仍允许明确的项目续接和偏好。要关闭项目续接，请另设 `project_continuity: false`。

### 静默补写与下一轮核对

- 正常回合结束时，`Stop` 在本地补写账本，始终返回 `{}`，不要求模型续答，也不调用额外的模型服务。账本第 6 节的自动区域最多保留 6 条近期记录，包括成功的工具写入、已在工作区核实存在的回复文件，以及用户确认进度的工作区卡片引用。文件出现不代表验收、选定底稿或通过测试。
- 偏好、更正和确认进度以当前有效卡片为准。账本只引用进度卡文件名，避免在撤销后恢复旧值。复杂取舍、未整理的更正、多次编辑或压缩检查点可触发一次核对提示。仅在紧接着的用户请求与任务相关且允许记忆时，`PreInvocation` 才提示模型结合现有证据按需补充。跳过无关请求，不保留待总结的回复副本。
- 可以按需新建会话账本。已固定的项目账本使用共享锁。用户中途修改、自动区域被手动编辑、目录受限、暂停、只读、分支对话、锁繁忙或空间不足时，跳过自动写入。请把手写内容放在 `context-anchor: receipts` 标记之外。
- 旧配置项 `enable_stop_review` 默认为 `true`。设为 `false` 会关闭回合结束的交付追踪、补写与后续提示，`PostToolUse` 仍可追踪成功的工具写入。

> 完整默认项见 [`config.default.json`](config.default.json)。

---

## 项目结构与测试

```text
context-anchor/
├── plugin.json                      # Antigravity 插件清单 (v0.9.1)
├── hooks.json                       # PreInvocation / PreToolUse / PostToolUse / Stop 钩子
├── config.default.json              # 默认节奏与分离式预算配置
├── rules/AGENTS.md                  # 常驻工作记忆协议
├── skills/context-anchor/SKILL.md   # /context-anchor 管理技能
├── scripts/
│   ├── common.py                    # 双域卡片扫描、关键词召回、锁与原子写入
│   ├── continuity.py                # 跨会话项目续接、底稿指纹校验与推断合并
│   ├── pre_invocation.py            # 按需建账、变更检测与压缩恢复
│   ├── post_tool_use.py             # 写前路径守卫、写后版本追踪与自写哈希记录
│   ├── recall.py                    # 历史原话回查与 Engramory 只读兼容
│   ├── stop_hook.py                 # 回合结束时静默处理交付与账本
│   ├── ledger_sync.py               # 有界文件记录、进度卡引用与下一轮核对
│   ├── ledger_tool.py               # 账本/卡片管理、promote、check 与 pin/unpin CLI
│   ├── install.ps1 / install.sh     # 跨平台安全安装与卸载脚本
└── tests/
    ├── test_project_recall.py       # 跨会话提问、撤销与项目快照去重
    ├── test_adaptive.py             # 口语选择、按需启动与重复回调
    ├── test_codex_lite.py           # 可选 Codex 适配器
    ├── test_context_anchor.py       # 核心账本、Hook 与压缩重锚回归测试
    ├── test_ledger_sync.py          # 静默补写、并发、去重与手动修改保护
    ├── test_continuity.py           # 自然中文项目续接、指纹核对与幽灵项合并测试
    ├── test_workspace_recall.py     # 长期偏好、撤销、多目录隔离与进度卡测试
    ├── test_desktop_callbacks.py    # Antigravity 桌面端转录回调与去重测试
    └── test_install_safety.py       # 跨平台安装安全回归测试
```

### 运行全量测试与校验

```bash
python -m unittest discover -s tests -v
agy plugin validate --strict .
```

---

## 隐私与安全设计

- **完全本地、零联网**：所有 Hook 与脚本仅读写本地文件，不发起任何网络请求（注意：注入进上下文的提示文本会随对话发送给宿主所选模型）。
- **涉密与凭据保护**：严禁在记忆中记录密码、API Key、Token 或私钥；在涉密目录放置空文件 `.codex-bridge-local-only` 即可让插件自动跳过该工作区。
- **Fail-Open 容错**：全部 4 类 Hook 遇到异常均以退出码 `0` 安全放行，绝不卡死正常对话。

## 版本记录

- **v0.9.1**：Stop 钩子改为本地静默补写第 6 节受管交付记录并恒定返回 `{}`，彻底消除 Antigravity 桌面端把正式回复折叠进 `Worked for ... >` 的问题；新增 `ledger_sync.py`（SHA-256 校验和保护、共享锁与下一轮相关请求单次可选提示），补强敏感编辑隔离与私密文件后缀过滤。
- **v0.9.0**：增加中文直接提问、字段更正与撤销，缩短项目续接消息，修复重复快照与试用意见误记。旧外部索引改为显式启用。
- **v0.8.0**：按需启动账本，支持口语指定项目和底稿，减少重复注入。新增可选的 Codex 只读适配器。
- **v0.7.0**：新增跨对话项目续接（`projects.json`）、用户指定底稿与最近实验版分离、文件 SHA-256 指纹校验、自然中文引号/不等式/寒暄兼容、自动推断项与正式项目无缝合并，并开放科研目录。
- **v0.6.x**：支持多项偏好自动拆分、命名偏好撤销、多目录组合独立隔离、转录延迟去重与到期过滤。
- **v0.5.x**：新增工作区索引、带步号原话回查、Engramory 只读兼容与分离式注入预算。
- **v0.4.0**：确立双域 × 双层架构（工作区共享记忆 + L1 6 节账本 + L2 直写卡片 + 去回声）。

## 开源协议

[MIT](LICENSE)
