# Context Anchor Lite for Codex（早期只读版）

新项目请使用独立的 [Codex Context Anchor](https://github.com/li-tao-yao/codex-context-anchor)。新插件自行维护项目决定，不依赖 Engramory。请勿同时加载两个版本。

这是一个可选的项目级只读钩子。它复用当前目录已有的 `.engramory-memory/MEMORY.md`，无需安装 Engramory 或 Antigravity，也不使用其他项目的记忆。普通提示不返回上下文。配置钩子后，每次提交提示仍有一次短 Python 进程的启动开销。

## 适用场景

- 说「继续上次的图版」「回查项目」「根据项目笔记核对底稿」时，提醒 Codex 在当前项目查阅相关指针。标题或文件名明确匹配时，最多给出 3 个本地文件名。
- 不复制索引正文和笔记内容，不运行笔记中的指令，不替 Codex 写入文件。若需要手工更新，请在项目原有工作流中明确指定。
- 执行目录必须与配置时的绝对路径相同。目录重定向、受保护目录、缺少索引、超过 25 KiB 的索引、归档链接和越界链接不会提供笔记文件名。
- 只在你信任且可以向当前模型提供文件名的项目启用。当前目录或其上级有 `.codex-bridge-local-only` 标记时静默。保密项目建议保持关闭。关闭此钩子不影响 Codex 自己的文件访问能力。

## 使用

1. 将 `anchor_lite.py` 保存在固定的可信路径。进入目标项目根目录，用 Python 3.9 或更新版本运行以下命令，替换为脚本的真实路径。

   ```powershell
   python -B "D:\tools\anchor_lite.py" --config
   ```

2. 核对打印的 JSON。把其中的 `UserPromptSubmit` 处理器合并到项目的 `.codex/hooks.json`，保留已有钩子。不要复制其他计算机或其他项目生成的命令。若采用内联 TOML 配置，按官方说明选择一种配置方式。
3. 新建会话，使用 `/hooks` 核对本地信任及启用状态。平时可直接说「继续上次的图版」。停用时仅移除对应的处理器。移动脚本或项目后需重新生成配置。

[Codex 官方 Hooks 文档](https://learn.chatgpt.com/docs/hooks) · [返回项目](../../README.md)
