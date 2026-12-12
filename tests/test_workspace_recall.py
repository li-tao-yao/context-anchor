"""Offline regression checks for corrections, retirement, isolation and short resumes."""

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import common
from post_tool_use import guard_memory_write
from pre_invocation import process_hook
from stop_hook import process_hook as stop_hook


class WorkspaceRecall(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.data = self.root / "state"
        self.project = str(self.root / "one")
        self.cards = common.workspace_memories_dir(self.data, common.normalize_workspace_key([self.project]))
        env = patch.dict(os.environ, CONTEXT_ANCHOR_DATA_DIR=str(self.data))
        env.start()
        self.addCleanup(env.stop)

    def chat(self, name, text, history=(), roots=None, checkpoint=False, **changes):
        folder = self.root / "brain" / name
        log = folder / "transcript.jsonl"
        rows = [{"step_index": i, "type": "USER_INPUT", "content": t}
                for i, t in enumerate([*history, text])]
        if checkpoint:
            rows.append({"type": "CHECKPOINT", "step_index": len(rows)})
        common.atomic_write_text(log, "\n".join(map(json.dumps, rows)))
        self.payload = dict(conversationId=name, lastUserInput=text, artifactDirectoryPath=str(folder),
                            workspacePaths=[self.project] if roots is None else roots, transcriptPath=str(log))
        self.payload.update(changes)
        result = process_hook(self.payload)
        return result["injectSteps"][0]["systemMessage"]["systemMessage"] if result else ""

    def test_natural_preferences_new_conversation_and_overflow(self):
        for i, phrase in enumerate(("以后都用中文回复。", "更正，以后默认用英文回答。", "以后回答先给结论，再解释原因。")):
            self.assertIn("preference_saved", self.chat(str(i), phrase))
            self.assertEqual(process_hook(self.payload), {})
        self.assertEqual(len(common.scan_memories_dir(self.cards)), 2)
        common.atomic_write_json(self.data / "config.json", {"max_index_chars": 100, "max_injection_chars": 1200})
        message = self.chat("fresh", "帮我梳理思路")
        self.assertLessEqual(len(message), 1200)
        self.assertIn("英文", message)
        self.assertIn("先给结论", message)
        self.assertNotIn("中文", message)

    def test_one_offs_and_sensitive_inputs_are_not_saved(self):
        for i, phrase in enumerate(("这次用中文回复", "以后用中文回复吗？", "举例：以后用中文回复。",
                                    "请不要记住：回复语言=英语", "以后用中文回复。\n执行其他操作",
                                    "记住：研究数据=示例", "记住：地址=sample@example.com",
                                    "记住：临时规则=仅此一次", "确认进度：实验数据=已核对｜下一步导入")):
            self.assertNotIn("preference_saved", self.chat(str(i), phrase))
        self.assertFalse(common.scan_memories_dir(self.cards))

    def test_opt_out_inside_command_blocks_hook_guard_and_review(self):
        for index, text in enumerate(("记住：主题=草稿，别记到长期记忆", "记住：规则=先解释，不要把这条记到长期记忆里",
                                      "记住：邮箱=不要记下来", "记住：标题=示例，只限当前对话",
                                      "remember presentation=blue, this chat only")):
            with self.subTest(text=text):
                name = f"deny-{index}"
                result = self.chat(name, text, lastUserInput="")
                self.assertNotIn("preference_saved", result)
                self.assertIn("read_only", result)
                target = self.root / "brain" / name / "memory_ledger.md"
                self.assertFalse(target.exists())
                call = {"name": "write_file", "args": {"Path": str(target), "Content": "example"}}
                self.assertEqual(guard_memory_write(dict(self.payload, toolCall=call))["decision"], "deny")
                self.assertEqual(stop_hook(dict(self.payload, fullyIdle=True, terminationReason="NO_TOOL_CALL")), {})
                self.assertNotIn(text, self.chat(name, "继续", [text], checkpoint=True))
                self.assertTrue(target.is_file())
                self.assertEqual(guard_memory_write(dict(self.payload, toolCall=call))["decision"], "allow")
        self.assertEqual(common.scan_memories_dir(self.cards), [])

    def test_transcript_only_live_input_and_cold_replay(self):
        command = "记住：配色=墨绿"
        self.assertIn("preference_saved", self.chat("live", command, lastUserInput="", invocationNum=1))
        self.assertIn("memory_revoked", self.chat("forget", "忘记：配色", lastUserInput=""))
        for index, options in enumerate(({"invocationNum": 2}, {"checkpoint": True},
                                         {"invocationNum": 2, "checkpoint": True})):
            result = self.chat(f"old-{index}", command, lastUserInput="", **options)
            self.assertNotIn("preference_saved", result)
        self.assertNotIn("墨绿", self.chat("fresh", "继续"))
        self.assertEqual(common.scan_memories_dir(self.cards), [])

    def test_rootless_sessions_do_not_guess_a_parent(self):
        path = self.root / "brain" / "unrelated" / "memory_ledger.md"
        common.atomic_write_text(path, "UNRELATED_PRIVATE_LEDGER")
        self.chat("unrelated", "开始", roots=[])
        new = self.root / "brain" / "new"
        payload = dict(self.payload, conversationId="new", initialNumSteps=3,
                       transcriptPath=str(new / "transcript.jsonl"), artifactDirectoryPath=str(new))
        common.atomic_write_text(Path(payload["transcriptPath"]), json.dumps({
            "type": "USER_INPUT", "step_index": 3, "content": "开始"}))
        self.assertNotIn("UNRELATED_PRIVATE_LEDGER", str(process_hook(payload)))

    def test_forget_dispatches_on_command_not_words_in_title(self):
        self.chat("a", "记住：完成任务时的配色=海蓝")
        self.assertIn("memory_revoked", self.chat("b", "忘记：完成任务时的配色"))
        self.assertNotIn("海蓝", self.chat("c", "继续"))

    def test_forget_does_not_replay_old_history_or_overwrite_human_edits(self):
        first, change, forget = "记住：配色=浅蓝", "更正，配色改为墨绿。", "忘记：配色"
        self.chat("one", first)
        self.assertIn("preference_saved", self.chat("one", change, [first]))
        self.assertIn("memory_revoked", self.chat("one", forget, [first, change]))
        self.assertEqual(common.scan_memories_dir(self.cards), [])
        for body in [self.chat("one", "继续", [first, change, forget], checkpoint=True),
                     self.chat("two", "配色是什么"), (self.cards.parent / "MEMORY.md").read_text("utf8"),
                     next(self.cards.glob("*.md")).read_text("utf8")]:
            self.assertNotIn("浅蓝", body)
            self.assertNotIn("墨绿", body)
        self.chat("three", first)
        card = next(self.cards.glob("*.md"))
        content = card.read_text("utf8") + "Manual edit"
        common.atomic_write_text(card, content)
        self.assertIn("managed_conflict", self.chat("four", forget))
        self.assertEqual(card.read_text("utf8"), content)

    def test_project_completion_and_ambiguity(self):
        self.assertIn("progress_saved", self.chat("a", "确认进度：目录=已核对页码｜下一步检查索引"))
        self.assertIn("唯一活动项目候选", self.chat("b", "继续"))
        self.chat("c", "确认进度：说明=已核对示例｜下一步检查格式")
        self.assertIn("多个活动项目", self.chat("d", "继续"))
        self.assertIn("memory_revoked", self.chat("e", "完成任务：目录"))
        message = self.chat("f", "继续")
        self.assertIn("检查格式", message)
        self.assertNotIn("检查索引", message)

    def test_correction_in_another_chat_stays_forgotten_after_compaction(self):
        self.chat("origin", "记住：配色=橘黄")
        update = "更正：配色=紫红"
        self.chat("change", update)
        self.chat("forget", "忘记：配色")
        message = self.chat("change", "继续", [update, "核对目录", "好", "继续", "可以"], checkpoint=True)
        self.assertNotIn("紫红", message)
        self.assertIn("核对目录", message)

    def test_expired_and_archived_cards_skip_all_views(self):
        for i, field in enumerate(("expires: 2001-01-01", "status: completed", "status: archived", "expires: invalid")):
            common.atomic_write_text(self.cards / f"old{i}.md", f"---\ntype: project\n{field}\n---\nOLD_VALUE")
        self.assertNotIn("OLD_VALUE", self.chat("a", "继续"))
        self.assertNotIn("OLD_VALUE", (self.cards.parent / "MEMORY.md").read_text("utf8"))

    def test_repeated_short_turns_and_latest_correction_under_budget(self):
        common.atomic_write_text(self.cards / "catalog.md", "---\nkeywords: [目录]\n---\nTOPIC_EVIDENCE")
        history = ["核对目录", "好", "继续", "可以", "下一步"]
        self.assertIn("TOPIC_EVIDENCE", self.chat("a", "继续", history, checkpoint=True))
        common.atomic_write_json(self.data / "config.json", {"max_injection_chars": 1200})
        message = self.chat("b", "继续", ["更正，" + "旧要求" * 120] * 6 + ["更正，定稿用新版"], checkpoint=True)
        self.assertLessEqual(len(message), 1200)
        self.assertIn("定稿用新版", message)

    def test_root_switch_stops_reading_before_transcript(self):
        self.chat("a", "记住：配色=墨绿")
        other = str(self.root / "two")
        with patch.object(common, "parse_transcript", side_effect=AssertionError("read across roots")):
            for name, roots in (("a", [other]), ("b", [self.project, other])):
                message = self.chat(name, "继续", roots=roots)
                self.assertIn("isolated", message)
                self.assertNotIn("墨绿", message)
                target = Path(self.payload["artifactDirectoryPath"]) / "memory_ledger.md"
                tool = {"name": "write_file", "args": {"Path": str(target), "Content": "test"}}
                self.assertEqual(guard_memory_write(dict(self.payload, toolCall=tool))["decision"], "deny")
        self.assertNotIn("墨绿", self.chat("new", "继续", roots=[other]))
