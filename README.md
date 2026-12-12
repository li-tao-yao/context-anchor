# Context Anchor

<p align="center">
  <strong>Two-Scope, Two-Tier Working Memory for Google Antigravity</strong><br/>
  面向 Google Antigravity 的零依赖双层工作记忆插件：工作区跨会话共享卡片 + 单会话 L1 进度账本 + L2 专题卡，4 轮复核、压缩后同步、零同轮写回声、原生 <code>/btw</code> 隔离继承。
</p>

<p align="center">
  <img alt="Version" src="https://img.shields.io/badge/version-v0.6.1-1f4e79?style=flat-square" />
  <img alt="Python" src="https://img.shields.io/badge/python-3.9%2B-3776ab?style=flat-square" />
  <img alt="Dependencies" src="https://img.shields.io/badge/dependencies-zero-2ea44f?style=flat-square" />
  <img alt="License" src="https://img.shields.io/badge/license-MIT-64748b?style=flat-square" />
</p>

---

## 解决什么问题？

在持续多日、跨越多个对话窗口的中大型工程与文档迭代中，AI 助手的记忆失效通常来自四个具体环节：

1. **新开会话即清零**：仅靠单会话草稿，同一工作区开第 2 个、第 20 个对话时又从空白开始，之前沉淀的偏好、历史纠正和项目进度全部丢失。
2. **看不清“任务做到哪一步了”**：把目标、结论和进度混写成几行抽象概括，缺少带验证证据的 `Done / In Progress / Blocked / Remaining` 清单，压缩后模型容易重复做或漏掉未完成项。
3. **写后回声与 L2 空转**：若 Hook 在模型刚改完账本后立刻把整份全文回注进历史轨迹，会不断堆叠重复文本；而如果 L2 卡片强依赖多参数 CLI 才能创建，模型日常根本不会使用。
4. **短续接漏召回**：只拿最后一句（如“继续按上轮方案改”）做关键词匹配时，前两轮的核心主题词无法参与召回。

**Context Anchor v0.6.1** 使用**纯 Python 标准库 + 本地 Markdown + Antigravity 原生生命周期 Hook（`PreInvocation` / `PreToolUse` / `PostToolUse` / `Stop`）**，在不污染代码仓库的前提下提供可检查的本地记忆与回查入口。

---

## 日常使用

| 单独发送的消息 | 当前工作区里的变化 |
| --- | --- |
| `以后都用中文回复。`、`以后回复简洁一点。`、`以后回答先给结论，再解释原因。` | 分别维护“回复语言”“回复篇幅”“回复顺序”。只识别有限的独立句式，临时要求、示例、问句和多行文本不触发这项自动保存。 |
| `更正，以后默认用英文回答。` | 原地更新“回复语言”。新会话和压缩后优先展示最多六条偏好摘要，当前指示优先。 |
| `记住：配色=浅蓝`、`更正，配色改为墨绿。` | 命名偏好可自定义。单独的命名更正只改已有的托管卡。 |
| `忘记：回复语言` | 用无正文的撤销标记覆盖插件自己生成的偏好卡。手工修改过的卡、独立笔记、宿主历史和备份保留。 |
| `确认进度：目录=已核对页码｜下一步检查索引`、`完成任务：目录` | 建立或更新单张进度卡，完成时清空其正文并撤销。仅记录用户已确认的非保密内容。 |
| `继续` | 新对话只有一张活动项目卡时提供候选证据，多个候选先核对。已有账本时优先沿用本会话。连续多轮短答仍会回查最近的有效主题。 |

可说「以后用简体中文回复，回答简洁一点，先给结论再展开」「记住：先跑单元测试再提交」或 “From now on, reply in English and keep answers concise.”。多项偏好按已支持的句式整体识别。命名值可包含少量已知描述，例如「记住：配色=深青底，银白字，编号雪雀73」。逗号后的其他请求、不明确的句尾或「仅本轮有效」等临时要求会跳过自动保存。解析器依据有限的规则工作，无法识别所有自然语言。请将非保密偏好单独成句，不要把待办或敏感材料放在同一条指令里。长规则可用「忘记：原规则」撤销。普通新会话可同时看到活动项目和偏好摘要，仍应先核对相关性。可用 `/codex-bridge 继续上次的目录索引` 明确请求续接。

宿主有步号时，插件按已看到的用户输入与尚未落盘的请求步号去重。同一步先收到空白回调、又收到可能来自旧步骤的文字时，以及连续缺行、无法区分原始请求时，先保留轮次并暂停写入，等当前用户行补齐后再确认。等待期间同名卡片已经在其他对话中撤销或更新时，保留较新的决定。旧回调不应解开当前拒存限制，也不应把只读状态带到下一轮。遇到一直没有补齐的记录，应以有效卡片和保存回执为准。仅靠缺少步号、转录和来源的重复文字无法可靠还原用户意图。缺少宿主步骤总数时，后续调用不能靠多条旧记录授权写入。初次只出现一条用户原文时，兼容路径允许后续第一次调用初始化一张新卡，但不得替换已有决定或恢复已撤销卡。首次载入多条记录且无法分清新旧指令时，单独再发一次更正。为判重保存的是本地会话指纹和步骤位置，不会复制历史对话原文。

分支不自动保存。多目录项目按同一组有效目录建立独立记忆区，顺序无关，既不读取单目录卡片，也不使用其中一个目录的项目账本和 Engramory 索引。以钩子给出的会话账本与工作区记忆路径为准。增删目录后请新开对话。任一目录受限则整组停用。手工卡可在前置元数据设置 `status: completed`、`status: archived` 或 `expires: YYYY-MM-DD`，到期日按本地日期从当天起停止召回。无效到期日期也跳过。普通的项目进展仍需由模型核实、归纳并更新卡片，插件不会自行判断测试通过。

### English quick guide

Standalone Chinese requests such as `以后都用中文回复。` set a workspace default. Use `remember theme=blue` to save a named preference and `forget theme` to revoke an unedited managed card. This clears the card body and refreshes the index. Host transcripts, manual notes and backups remain. A short “continue” can surface one active workspace project for verification. Multiple candidates require disambiguation. A stable set of roots has a separate shared store, independent of folder order. Changing that set suspends memory for the existing conversation. Start a new conversation to use the new set. Set `status: completed` or `expires: YYYY-MM-DD` to retire a manual card. Ambiguous replays and missing user steps can delay automatic writes until a matching transcript entry arrives. On hosts without a reliable step count, a secondary call cannot overwrite an existing decision based on a stale transcript. Send named preferences separately from questions or follow-up work. Verify the active card and receipt before relying on it. Hooks make no network calls. Injected text may be sent to the host’s model. Keep confidential work out of memory.


- 长对话中可直接说“继续按上轮方案做，先核对我改过的要求”。插件在当前会话的用户发言中查找相关更正，按先后顺序提供少量带步号的原话。普通日志出现截断标记时，仅核对同会话完整日志中步号和首尾文字一致的用户发言。长消息优先保留与本次问题相关的更正。由模型核对当前决定与实际文件。
- 需要跨会话保留非保密偏好时，单独发送 `记住：封面配色=深蓝底白字`。同名更新会替换旧值。工作区索引位于共享卡片目录上一级的 `MEMORY.md`。已有 Engramory 工作区可读取其索引和已引用卡片。
- 明确说“继续上次的某项任务”才检索同一工作区的候选私有账本。遇到多个近似候选时先核对具体对话。普通新会话使用共享卡片。
- 历史摘录临时生成。自动识别范围之外的任务账本和卡片仍需模型或用户维护。请勿将保密稿件、专利、研究数据或凭据存入记忆。插件不改变宿主模型的上下文窗口。

## 双域 × 双层架构

```mermaid
flowchart LR
    U["用户输入 (lastUserInput)"] --> P["PreInvocation Hook"]
    P -->|"首轮 / 外部变更 / 压缩 / 每 4 轮复核"| L1["会话 L1 进度账本<br/>memory_ledger.md<br/>目标 · 硬约束 · 任务进度 · 共识 · 否决 · 下一步"]
    P -->|"实时扫描磁盘目录 (无漂移)"| W["工作区共享记忆卡<br/>plugin_data/workspaces/<hash>/memories/*.md<br/>project · feedback · user · reference"]
    P -->|"实时扫描 + 上下文关键词匹配"| L2["会话 L2 专题卡<br/>memories/*.md"]
    L1 --> A["Antigravity Agent"]
    W --> A
    L2 --> A
    A -->|"write_file / edit_file"| PT["PostToolUse Hook<br/>记录自写哈希 (消除回声) + 编辑计数"]
    A -->|"正常回合结束"| ST["Stop Hook<br/>压缩后 / 4 轮 / 多处改动漏更时单次提醒"]
```

### 核心设计

1. **工作区共享记忆（跨会话接力，不污染 Git 仓库）**
   - 存放于本地插件数据目录 `~/.gemini/antigravity/plugin_data/context-anchor/workspaces/<slug-hash>/memories/*.md`，不往你的项目目录乱塞文件。
   - 按 `type: project | feedback | user | reference` 组织原子 Markdown 卡片（`project` 与 `feedback` 建议写明 **`Why:`** 与 **`How to apply:`**）。
   - 同一工作区新开任何对话，首轮即自动注入实时派生的 **Workspace Shared Memory Index**，让新会话立刻看见历史纠正、偏好和多条并行任务进度，同时保持各自会话 L1 互不干扰。
2. **会话 L1 进度账本（6 大结构化板块）**
   - `1. Goal & Scope` · `2. Hard Constraints` · **`3. Task Progress`（`Done [with evidence]` / `In Progress` / `Blocked` / `Remaining`）** · `4. Current Consensus` · `5. Rejected & Pitfalls` · `6. Active Files & Next`。
   - 原地覆写最新定稿，高危红线永远留在 L1，不下沉到冷区。
3. **零摩擦 L2 直写 + 实时派生索引 + 上下文关键词召回**
   - 直接用 `write_file` / `edit_file` 编写 `memories/*.md` 或工作区共享卡片即可生效，`ledger_tool.py` 仅作可选辅助。
   - `PreInvocation` 每次直接扫描真实目录生成索引，彻底消除索引与文件脱节。
   - 短续接语句（如“继续”“按上轮”“next”）自动联合前两轮用户请求正文及 L1 目标/进度段做召回；支持中文单字领域词与英文词边界匹配；按 `(轮次, 压缩世代, 命中卡片指纹)` 去重。
4. **消除同轮写后回声 + 4 轮 / 压缩后 / 重要改动三触发写入**
   - `PostToolUse` 精确记录模型自写哈希：同轮内模型刚写完账本，不再把整份全文重复回注进对话历史；而你自己在侧栏手动编辑或跨轮变化仍会立刻生效。
   - **每 4 轮**触发一次周期复核与重锚；**每次 `CHECKPOINT` 压缩后**立即重注并要求核对同步；**`Stop` Hook** 在压缩后未同步、第 4 轮纯文字对话、用户更正、满 4 轮且有实质操作、或本轮修改了 ≥2 个工作区文件却未更新记忆时做**最多一次**轻量提醒（严格防死循环）。

---

## 分离式容量预算（为什么不盲目堆大单文件？）

`v0.5.0` 将 **L1 正文预算**、**索引预算** 与 **L2 卡片预算** 彻底解耦，避免 L2 卡片增多误伤 L1，同时因为消除了同轮写后回声，总体上下文占用反而更省：

| 层级 | 默认上限 | 说明 |
| :--- | :--- | :--- |
| **L1 核心正文**（不含索引块） | `<= 140 行` / `5500 字符` / `16 KB` | 留足中文 `Task Progress` 与 `Why / How to apply` 空间，同时保持精悍可读 |
| **实时索引区**（工作区 / 会话各自计算） | `<= 30 条` / `<= 2500 字符` | 超限时优雅截断并附 `Showing X/Y`，杜绝索引撑爆上下文 |
| **单张 L2 卡片**（会话 & 工作区） | `<= 200 行` / `8000 字符`（软上限） | 未召回时 **0 Token 占用**，命中后按需 `read_file` |
| **单次注入总防线** | `<= 9000 字符` | 超限时优先保留硬约束、最新基准、文件和相关证据，附省略提示 |

---

## 生命周期 Hook 与触发策略

| Hook 事件 | 触发条件 | 动作 |
| :--- | :--- | :--- |
| **`PreInvocation`** | Turn 1（`auto_start: true`） | 初始化 6 节模板 + 注入工作区共享索引（自动跳过后台子代理） |
| **`PreInvocation`** | 外部编辑 / 跨作用域切换 | `changed`：注入最新 L1（**同轮模型自写静默消重，不回声**） |
| **`PreInvocation`** | `transcript.jsonl` 新增 `CHECKPOINT` | `compacted`：立即恢复 L1 与双范围索引，并要求核对同步一次 |
| **`PreInvocation`** | 距上次注入或复核满 **4 轮** | `reanchor`：重锚 L1 并触发 4 轮记忆复核；若仍为空模板则补发填充提示 |
| **`PreInvocation`** | 命中会话或工作区 L2 关键词 | `l2_hint`：注入精简 `read_file` 提示（支持短续接与压缩后重提示） |
| **`PreInvocation`** | `/btw` 分支或升级对话 | `inherited`：隔离复制父会话 L1 与 `memories/*.md`。未打开工作区时，须由宿主明确提供 `parentConversationId` 才能继承，单凭两个对话的步号相近不会复制内容。 |
| **`PreToolUse`** | 写入账本与记忆卡之前 | 对照当前账本路径，拦截错误目标和敏感内容，常规文件照常处理 |
| **`PostToolUse`** | 写入文件工具成功执行 | 静默更新自写哈希与工作区编辑计数（始终返回 `{}`） |
| **`Stop`** | 正常结束且未更新记忆，命中压缩未同步 / 用户更正 / 4 轮纯文字或活跃 / ≥2 处工作区编辑 | 每轮最多返回 1 次 `continue` 轻量提醒（受 `continuationActive` / `executionNum` / `fullyIdle` 多重防循环保护） |

---

## 快速开始

**环境要求**：Python 3.9+（纯标准库，**零第三方包、零数据库、零外部 API 费用**）。

### 安装（Windows）

```powershell
git clone https://github.com/li-tao-yao/context-anchor.git
cd context-anchor
.\scripts\install.ps1
```

插件将同步至 `C:\Users\<用户名>\.gemini\config\plugins\context-anchor\`。在 Antigravity 桌面端左侧 **Customizations → Installed** 中确认 **Context Anchor** 已开启，即可对所有项目自动生效。

### 安装（macOS / Linux）

```bash
git clone https://github.com/li-tao-yao/context-anchor.git
cd context-anchor
chmod +x ./scripts/install.sh
./scripts/install.sh
```

### 更新与验证

```powershell
git pull
python -m unittest discover -s tests -v
.\scripts\install.ps1
```

### 卸载

```powershell
.\scripts\install.ps1 -Uninstall
```

---

## 常用指令与 CLI 速查

### 对话内指令（`/context-anchor`）
- `/context-anchor start`：初始化并填充 6 节 L1 账本
- `/context-anchor compact`：整理 L1、将明细下沉为 L2 卡片并运行 `check`
- `/context-anchor pin` / `unpin`：安全固定到 `.agents/context-anchor/` 或校验后迁回会话目录
- `/context-anchor pause` / `resume`：暂停或恢复当前账本注入
- `/context-anchor status`：查看工作区共享记忆数、会话模式、体积与继承状态

### CLI 辅助命令（`scripts/ledger_tool.py`）

```powershell
# 查看当前工作区共享记忆目录与卡片数
python scripts/ledger_tool.py workspace-path --workspace "<workspace_root>"

# 直接新建或覆写一张工作区共享卡片（project | feedback | user | reference）
python scripts/ledger_tool.py memory-save --scope workspace --workspace "<workspace_root>" `
  --name "api_contract" --type feedback --title "接口字段规范" `
  --trigger "修改后端接口前必读" --keywords "接口,字段,错误码,API" `
  --summary "统一分页响应和模块错误码前缀" --body-file "note.md"

# 将会话 L2 卡片提升为工作区共享卡片
python scripts/ledger_tool.py promote --source "<session_card.md>" `
  --workspace "<workspace_root>" --name "api_contract" --type feedback

# 校验 L1 体积、必填 6 节（含 Task Progress）、空白模板、L2 卡片超限与索引一致性
python scripts/ledger_tool.py check --target "<ledger_path>"
```

---

## 个性化配置

如需覆写默认参数，新建 `~/.gemini/antigravity/plugin_data/context-anchor/config.json`（升级插件时自动保留）：

```json
{
  "auto_start": true,
  "skip_subagents": true,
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
  "l2_keyword_hints": true,
  "l2_max_hint_matches": 4,
  "enable_stop_review": true
}
```

---

## 项目结构

```text
context-anchor/
├── plugin.json                      # Antigravity 插件清单 (v0.6.1)
├── hooks.json                       # PreInvocation + PreToolUse + PostToolUse + Stop 生命周期钩子
├── config.default.json              # 4 轮节奏与分离式预算默认配置
├── assets/logo.svg                  # 插件图标
├── rules/AGENTS.md                  # 常驻工作记忆协议
├── skills/context-anchor/SKILL.md   # /context-anchor 管理技能
├── scripts/
│   ├── common.py                    # 双域卡片扫描、上下文召回、BOM/引号转录解析、文件锁与原子注册表
│   ├── pre_invocation.py            # PreInvocation 实时索引、去回声与 4 轮/压缩重锚引擎
│   ├── post_tool_use.py             # 写入前路径核对、写入后哈希和编辑跟踪
│   ├── recall.py                    # 限长回查、跨会话匹配与 Engramory 只读接入
│   ├── stop_hook.py                 # Stop 单次记忆复核与防循环保护
│   ├── ledger_tool.py               # 双范围记忆管理、promote、check 与事务式 pin/unpin 工具
│   ├── install.ps1                  # Windows 安装 / 更新 / 卸载脚本
│   └── install.sh                   # macOS / Linux 安装脚本（自动将 4 类 Hook 的解释器改为 python3）
└── tests/
    ├── test_workspace_recall.py     # 偏好、撤销、进度和工作区隔离
    ├── test_install_safety.py       # 安装安全回归
    └── test_context_anchor.py       # 单元与集成回归测试
```

## 版本记录

- **v0.6.1** 支持可拆分的多项偏好、独立的项目与偏好摘要预算、标题和摘要匹配。修复转录延迟和失效卡片误判，按目录组合隔离记忆。
- **v0.6.0** 增加中文长期偏好识别、偏好撤销、已确认进度卡、过期过滤、连续短句续接与工作区切换保护。
- **v0.5.1** 仅凭成功回执确认写账本，支持 `更正：已有名称=新值`。只在明确续接且主题匹配时提供旧会话候选。受保护来源不能导入共享记忆。
- **v0.5.0** 增加纯文字回查、压缩后带步号的更正、工作区索引、命名偏好和 Engramory 只读兼容。单次注入按总字符数截取。
- **v0.4.0**：新增跨会话工作区共享记忆层（零仓库污染）、6 节任务进度 L1 模板（`Task Progress` + `Why/How to apply`）、4 轮检查重锚与压缩后同步、`PostToolUse` 彻底消除同轮写后回声、`Stop` 单次防漏更提醒、零摩擦 L2 直写与实时派生索引、短续接上下文召回、分离式预算（L1 `140行/5500字/16KB` + 索引 `2500字` + L2单卡 `200行/8000字`）、事务式安全 `pin`/`unpin`、分会话原子注册表与真实 Antigravity 转录格式兼容（68 项测试全通过）。
- **v0.3.0**：引入 L1 + L2 分层架构、关键词定向提醒（`l2_hint`）与中英文字符预算。
- **v0.2.0**：完善 `/btw` 真父对话定位、移除 `systemMessage.metadata` 兼容宿主、默认首轮 `auto_start`。
- **v0.1.0**：初版单文件 L1 工作记忆账本与项目固定模式。

## 隐私与安全

- 插件直接在本地读写，无网络调用。**注入内容可能由宿主发送给所选模型**。关键词过滤无法识别全部敏感材料。涉密目录可在工作区或上级目录放置空文件 `.codex-bridge-local-only`，使插件跳过该工作区账本和转录。
- 严格禁止在记忆文件中写入密码、API Key、Token、Cookie 或私钥明文。
- 4 类 Hook 均采用 **Fail-Open** 设计。发生异常时，`PreToolUse` 默认放行，返回 `{"decision": "allow"}`，其余 3 类 Hook 返回 `{}`。四者均以退出码 `0` 结束。

## License

MIT
