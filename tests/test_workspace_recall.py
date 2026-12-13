"""Offline regression checks for corrections, retirement, isolation and short resumes."""

import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import common
import recall
from post_tool_use import guard_memory_write
from pre_invocation import process_hook
from stop_hook import process_hook as stop_hook


class WorkspaceRecall(unittest.TestCase):
    def setUp(self):
        temporary = common.RetryingTemporaryDirectory()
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

    def test_compound_colloquial_preferences_deduplicate_and_recall(self):
        for i, short in enumerate(("不要废话", "少说废话", "别啰嗦", "不要啰嗦", "少废话")):
            text = "以后回复简洁一点，" + short
            self.assertEqual(recall.memory_requests(text), [("save", "回复篇幅", "简洁")])
            self.assertIn("preference_saved", self.chat(f"brief-{i}", text))
        for i, order in enumerate(("直奔主题", "直接说重点", "先说重点")):
            self.assertIn("preference_saved", self.chat(f"order-{i}", "今后" + order + "，少废话"))
        current = {c["title"]: c["summary"] for c in common.scan_memories_dir(self.cards)}
        self.assertEqual(current, {"回复篇幅": "简洁", "回复顺序": "先给结论"})
        message = self.chat("review", "继续", checkpoint=True)
        for value in current.values():
            self.assertIn(value, message)

    def test_short_reply_synonyms_merge_in_either_order_and_reject_detail(self):
        from itertools import product
        for word in ("简短", "精简", "简洁"):
            self.assertEqual(recall.memory_requests("以后回答" + word), [("save", "回复篇幅", word)])
        brief = ("回复简短一点", "回复精简一点", "回复简洁一点")
        informal = ("少说废话", "不要废话", "别啰嗦", "不要啰嗦", "少废话")
        for first, second in product(brief, informal + brief):
            for pair in ((first, second), (second, first)):
                text = "以后" + "，".join(pair)
                self.assertEqual(recall.memory_requests(text), [("save", "回复篇幅", "简洁")], text)
        for i, text in enumerate(("以后回复简短一点，少说废话", "以后少说废话，回复简短一点", "以后回复精简一点，不要废话")):
            self.assertIn("preference_saved", self.chat(f"synonym-{i}", text))
        for short in informal + brief:
            for pair in (("回复详细一点", short), (short, "回复详细一点")):
                text = "以后用英文回复，" + "，".join(pair)
                self.assertFalse(recall.memory_requests(text), text)
        for i, text in enumerate(("以后回复详细一点，不要废话", "以后回复详细一点，少说废话", "以后少说废话，回复详细一点")):
            self.assertNotIn("preference_saved", self.chat(f"detail-{i}", text))
        self.assertEqual([(c["title"], c["summary"]) for c in common.scan_memories_dir(self.cards)],
                         [("回复篇幅", "简洁")])

    def test_explicit_short_rule_families_share_save_and_forget_titles(self):
        bodies = [part + "用模拟数据" for part in ("不要", "不要再", "别", "禁止", "严禁", "切勿", "不得", "避免")]
        bodies.extend(("统一用中文", "全部用中文", "仅用中文", "只用中文", "保持简洁", "遵循项目规范"))
        bodies.extend("代码注释" + part + "用中文" for part in
                      ("统一", "一律", "全部", "必须", "务必", "默认", "优先", "不要", "禁止", "严禁", "不得"))
        bodies.extend(("代码注释只用中文", "代码注释仅用中文", "每次核对路径", "始终检查版本",
                       "一律运行测试", "优先使用本地工具", "默认检查路径", "First run tests", "Always run tests",
                       "Never use mock data", "Do not use mock data", "Avoid fake data"))
        for body in bodies:
            with self.subTest(body=body):
                self.assertEqual(recall.memory_requests("Remember: " + body), [("save", body, body)])
                self.assertEqual(recall.memory_requests("Forget: " + body), [("forget", body, "")])

    def test_list_correction_recall_does_not_restore_revoked_history(self):
        first = "记住：技术栈=Python 3.11，PyTorch"
        change = "更正，技术栈改成Python 3.12、NumPy"
        for i, text in enumerate((first, change)):
            self.assertIn("preference_saved", self.chat(f"author-{i}", text))
        result = self.chat("summarize", "技术栈", [first, change], checkpoint=True)
        self.assertIn("Python 3.12、NumPy", result)
        self.assertNotIn("PyTorch", result)
        self.assertIn("memory_revoked", self.chat("remove", "忘记：技术栈"))
        result = self.chat("reader", "继续", [first, change], checkpoint=True)
        self.assertNotIn("PyTorch", result)
        self.assertNotIn("NumPy", result)

    def test_one_offs_and_sensitive_inputs_are_not_saved(self):
        for i, phrase in enumerate(("这次用中文回复", "以后用中文回复吗？", "举例：以后用中文回复。",
                                    "请不要记住：回复语言=英语", "以后用中文回复。\n执行其他操作",
                                    "记住：保密资料=示例", "记住：地址=sample@example.com",
                                    "记住：临时规则=仅此一次", "确认进度：保密资料=已核对｜下一步导入")):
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

    def _assert_no_memory_write(self, name, text):
        before = {p.name: p.read_bytes() for p in self.cards.glob("*.md")}
        self.assertTrue(recall.unconfirmed_preference(text, {}))
        self.assertEqual(recall.memory_requests(text), [])
        result = self.chat(name, text)
        self.assertNotIn("preference_saved", result)
        self.assertIn("read_only", result)
        self.assertTrue(common.load_state(self.data, name)["memory_read_only"])
        ledger = self.root / "brain" / name / "memory_ledger.md"
        for target in (ledger, self.cards / "manual.md"):
            call = {"name": "write_file", "args": {"Path": str(target), "Content": "example"}}
            self.assertEqual(guard_memory_write(dict(self.payload, toolCall=call))["decision"], "deny")
        self.assertEqual(stop_hook(dict(self.payload, fullyIdle=True, terminationReason="NO_TOOL_CALL")), {})
        self.assertFalse(ledger.exists())
        self.assertEqual({p.name: p.read_bytes() for p in self.cards.glob("*.md")}, before)

    def test_opt_out_tails_prevent_creation_and_correction(self):
        for verb in ("记住", "更正"):
            if verb == "更正":
                self.assertIn("preference_saved", self.chat("original", "记住：技术栈=Python 3.11"))
            for i, tail in enumerate(("别存了", "别记了", "别存这条", "不用存了", "不要记了", "别留档了",
                                      "别记这句", "别记这条", "别记这个", "无需再存这一条了。", "禁止记它",
                                      "不准存下来了", "不得留档吧", "请勿再记下来吧！", "别 存 这 条，继续",
                                      "别记这条了吧", "别存下来了吧。", "不需要存了", "不必存了", "别存档了",
                                      "不要存档", "这条不存", "这条不存了", "这条不存了吧", "这句不记", "这句不记了吧",
                                      "本条不要存", "该句不记下来了吧。", "不想存了", "不能存档", "不允许存",
                                      "不可再留档", "不许记了", "不存了", "不记了", "不留档了", "不存档了",
                                      "这条先不存了", "这条就不存了", "这条还是不存了吧", "这句暂时不记了",
                                      "该条也不存档", "本条都不留档", "先不存", "暂不存", "就不存了",
                                      "不记下来了吧。", "还是不存档了吧！")):
                with self.subTest(verb=verb, tail=tail):
                    text = f"{verb}：技术栈=Python、PyTorch，{tail}"
                    self.assertTrue(common.excludes_memory(text))
                    self._assert_no_memory_write(f"refuse-{verb}-{i}", text)
            self._assert_no_memory_write(f"refuse-rule-{verb}", f"{verb}：不要用模拟数据，这条不存了吧")

    def test_temporary_questions_and_extra_tasks_block_rules_and_lists(self):
        for i, (base, tails) in enumerate((
            ("记住：不要用模拟数据", ("仅本周有效", "今天", "本周", "临时", "暂且", "先用一次", "并修报错")),
            ("记住：提交前运行测试", ("可以不", "行不行", "好不好", "对不对", "能不能", "成不成。",
                               "要不要", "并修一下报错", "并改一下配置", "，修好报错")),
            ("记住：技术栈=Python、PyTorch", ("，修一下报错", "并修个错误", "、改一下配置", "，这周",
                                           "这一周", "仅今天", "今日", "暂定", "，行不", "好不", "对不", "能不")),
        )):
            for j, tail in enumerate(tails):
                with self.subTest(base=base, tail=tail):
                    self._assert_no_memory_write(f"mixed-{i}-{j}", base + tail)

        qualifiers = ("仅本月有效", "仅下周有效", "下个月", "这几天", "短期", "短期有效", "短期内",
                      "并改配置", "并改代码", "，改配置", "，改代码", "，修报错", "、改文件", ",改脚本",
                      "并且调整参数", "以及调试代码", "，删掉文件", "，补充文档", "同时加上标题",
                      "仅一周有效", "仅三天有效", "，仅三天有效", "先用三天", "两天内有效", "3天有效",
                      "两小时内", "只用几轮", "短期用", "本月使用。", "下周生效",
                      "并改颜色", "，改颜色", "并改按钮颜色", "，改按钮颜色", "、改UI主题")
        for verb in ("记住", "更正"):
            if verb == "更正":
                self.assertIn("preference_saved", self.chat("baseline", "记住：技术栈=Python 3.11"))
            for i, body in enumerate(("不要用模拟数据", "提交前运行测试", "技术栈=Python、PyTorch")):
                for j, tail in enumerate(qualifiers):
                    with self.subTest(verb=verb, body=body, tail=tail):
                        self._assert_no_memory_write(f"mixed-{verb}-{i}-{j}", f"{verb}：{body}{tail}")
            for i, value in enumerate(("改颜色", "改按钮颜色、Python")):
                with self.subTest(verb=verb, value=value):
                    self._assert_no_memory_write(f"change-{verb}-{i}", f"{verb}：技术栈={value}")
        for i, text in enumerate(("纠正 提交前运行测试，改代码", "更新偏好：不要用模拟数据仅本月有效",
                                  "remember: Always run tests，改配置", "更正，技术栈改成Python、NumPy，改配置")):
            with self.subTest(text=text):
                self._assert_no_memory_write(f"mixed-other-{i}", text)

    def test_regular_rules_lists_and_negative_preferences_still_save(self):
        for text in ("不要记录日志", "别记这个单词", "别存这条路径", "不要记错时间", "这条不存路径", "这句不记单词",
                     "这条先不存路径", "这句就不记单词", "暂不存档文件", "先不记录日志"):
            self.assertFalse(common.excludes_memory(text), text)
        self.assertTrue(common.excludes_memory("不要记录日志到长期记忆"))
        for i, text in enumerate(("更正，改为橙色", "更正：修改标题")):
            name = f"review-{i}"
            self.assertFalse(recall.unconfirmed_preference(text, {}))
            self.assertEqual(recall.memory_requests(text), [])
            self.chat(name, text)
            self.assertFalse(common.load_state(self.data, name)["memory_read_only"])
            review = stop_hook(dict(self.payload, fullyIdle=True, terminationReason="NO_TOOL_CALL"))
            self.assertEqual(review["decision"], "continue")
            self.assertIn("memory_ledger.md", review["reason"])
        self.assertEqual(recall.memory_requests("忘记：本周目标"), [("forget", "本周目标", "")])
        self.assertEqual(recall.memory_requests("确认进度：功能=已核对本周结果｜下一步检查索引"),
                         [("progress", "功能", "已核对本周结果。下一步 检查索引")])
        for i, (text, action, title, value) in enumerate((
            ("记住：技术栈=Python 3.11，PyTorch", "save", "技术栈", "Python 3.11，PyTorch"),
            ("更正：技术栈=Python 3.12、PyTorch、NumPy", "correct", "技术栈", "Python 3.12、PyTorch、NumPy"),
            ("更正：技术栈改为Python 3.11、PyTorch", "correct", "技术栈", "Python 3.11、PyTorch"),
            ("记住：报告章节=短期目标、长期目标", "save", "报告章节", "短期目标、长期目标"),
            ("更正：报告章节=短期目标，长期目标", "correct", "报告章节", "短期目标，长期目标"),
            ("记住：图表=本月用电量、上月用电量", "save", "图表", "本月用电量、上月用电量"),
            ("更正：图表=本月用电量，上月用电量", "correct", "图表", "本月用电量，上月用电量"),
            ("记住：用户分组=短期用户、长期用户", "save", "用户分组", "短期用户、长期用户"),
            ("更正：用户分组=短期用户，长期用户", "correct", "用户分组", "短期用户，长期用户"),
            ("记住：指标=本月使用量、上月使用量", "save", "指标", "本月使用量、上月使用量"),
            ("记住：栏目=改良方案、改进方向", "save", "栏目", "改良方案、改进方向"),
            ("记住：图表=本月销量、上月销量", "save", "图表", "本月销量、上月销量"),
            ("更正：图表=本月销量，上月销量", "correct", "图表", "本月销量，上月销量"),
            ("记住：不要用模拟数据", "save", "不要用模拟数据", "不要用模拟数据"),
            ("记住：不要随意改代码", "save", "不要随意改代码", "不要随意改代码"),
            ("记住：不要直接改配置", "save", "不要直接改配置", "不要直接改配置"),
            ("记住：提交前运行测试", "save", "提交前运行测试", "提交前运行测试"),
            ("记住：不要记录日志", "save", "不要记录日志", "不要记录日志"),
            ("记住：配色=不要红色", "save", "配色", "不要红色"),
            ("记住：格式=可以不加粗", "save", "格式", "可以不加粗"),
        )):
            with self.subTest(text=text):
                self.assertFalse(common.excludes_memory(text))
                self.assertFalse(recall.unconfirmed_preference(text, {}))
                self.assertEqual(recall.memory_requests(text), [(action, title, value)])
                self.assertIn("preference_saved", self.chat(f"valid-{i}", text))
                cards = [c["summary"] for c in common.scan_memories_dir(self.cards) if c["title"] == title]
                self.assertEqual(cards, [value])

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
