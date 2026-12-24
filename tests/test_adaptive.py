"""Default 0.8 behavior. Exercise the same payloads as the desktop hooks."""
import json
import unittest

import test_continuity as fixtures
from common import atomic_write_json, atomic_write_text, load_state


class AdaptiveTests(unittest.TestCase):
    def setUp(self):
        self.host = host = fixtures.Continuity()
        host.setUp()
        self.addCleanup(host.doCleanups)
        self.turn = host.turn
        self.work = host.work
        self.data = host.data
        self.deck = self.work / "讲义_v9.pptx"
        self.deck.write_bytes(b"base")

    def ledger(self, cid):
        return self.host.home / "brain" / cid / "memory_ledger.md"

    def start(self):
        return self.turn("a", "帮我接着做交大汇报模板，就用讲义_v9.pptx 那版当底稿，配色墨绿，下一步先核对第七页。")

    def test_natural_workflow_selects_v9_instead_of_v15(self):
        self.assertIn("用户指定底稿：讲义_v9.pptx", self.start())
        self.assertEqual(self.host.invoke(invocationNum=1), "")
        self.host.written("讲义_v15.pptx")
        resume = self.turn("b", "继续上次的交大汇报模板，如果太暗就试一下红色。")
        for text in ("用户指定底稿：讲义_v9.pptx", "最近观察到的文件：讲义_v15.pptx", "配色：墨绿", "下一步：核对第七页"):
            self.assertIn(text, resume)
        self.assertNotIn("红色", resume)
        self.assertNotIn("## 1. Goal", resume)
        self.assertEqual(self.host.stop(), {})
        self.assertEqual(self.deck.read_bytes(), b"base")

    def test_plan_mode_keeps_original_host_receipt(self):
        msg = self.turn("plan", "/plan 帮我接着做松林汇报，就用讲义_v9.pptx 那版当底稿，配色墨绿，下一步先核对第七页。不要调用工具。")
        self.assertIn("用户指定底稿：讲义_v9.pptx", msg)
        self.assertIn("配色：墨绿", self.turn("next", "/plan 继续上次的松林汇报"))
        self.assertEqual(self.host.invoke(invocationNum=1), "")

    def test_auto_start_false_preserves_projects_and_receipts(self):
        atomic_write_json(self.data / "config.json", {"auto_start": False})
        self.start()
        self.host.written("讲义_v15.pptx")
        resumed = self.turn("b", "帮我接着做交大汇报模板")
        self.assertIn("讲义_v9.pptx", resumed)
        self.assertIn("讲义_v15.pptx", resumed)
        self.assertFalse(self.ledger("a").exists())
        self.assertFalse(self.ledger("b").exists())

    def test_one_offs_do_not_accumulate_blank_ledgers_or_periodic_prompts(self):
        for i in range(10):
            self.assertEqual(self.turn("x", f"一小时等于多少分钟？第{i}问"), "")
            self.assertEqual(self.host.stop(), {})
        self.assertFalse(self.ledger("x").exists())
        self.assertFalse((self.data / "workspaces").exists())

    def test_no_default_index_dump_on_greeting(self):
        self.turn("setup", "记住：配色=松绿")
        self.assertEqual(self.turn("cold", "你好！"), "")
        self.assertIn("松绿", self.turn("cold", "我喜欢什么配色？"))

    def test_no_timer_prompts_with_ledger_disabled(self):
        atomic_write_json(self.data / "config.json", {"auto_start": False})
        for i in range(10):
            self.assertEqual(self.turn("x", f"问题{i}"), "")

    def test_deferred_until_real_work(self):
        self.assertEqual(self.turn("a", "你好"), "")
        self.host.written("one.txt")
        self.host.written("two.txt")
        message = self.host.invoke(invocationNum=2)
        self.assertIn("initialized", message)
        self.assertNotIn("State the core objective", message)
        self.assertTrue(self.ledger("a").exists())
        self.assertEqual(self.host.invoke(invocationNum=3), "")

    def test_stop_keeps_edit_counts_without_requesting_another_reply(self):
        self.turn("a", "分阶段实现校验")
        self.host.written("first.py")
        self.host.written("second.py")
        self.assertEqual(self.host.stop(), {})
        self.assertEqual(load_state(self.data, "a")["workspace_edits_since_ledger_update"], 2)
        self.turn("a", "现在解释一下")
        self.assertEqual(self.host.stop(), {})
        self.host.written("third.py")
        self.assertEqual(self.host.stop(), {})
        self.assertEqual(load_state(self.data, "a")["workspace_edits_since_ledger_update"], 3)

    def test_empty_existing_template_is_quiet_at_checkpoint(self):
        from common import DEFAULT_LEDGER_TEMPLATE
        atomic_write_text(self.ledger("a"), DEFAULT_LEDGER_TEMPLATE)
        self.assertEqual(self.turn("a", "你好", compact=True), "")
        self.assertEqual(self.host.stop(), {})

    def test_ordinary_turns_only_replay_changed_ledger_and_new_checkpoints(self):
        atomic_write_text(self.ledger("a"), "核实证据 903")
        self.assertIn("核实证据 903", self.turn("a", "查阅说明"))
        for n in range(10):
            self.assertEqual(self.turn("a", f"主题 {n}"), "")
            self.assertEqual(self.host.stop(), {})
        atomic_write_text(self.ledger("a"), "外部变更 904")
        self.assertIn("外部变更 904", self.turn("a", "检查文件"))
        self.assertIn("外部变更 904", self.turn("a", "复核进度", compact=True))
        self.assertEqual(self.host.invoke(invocationNum=1), "")

    def test_scope_isolation_without_ledger(self):
        self.start()
        other = self.host.home / "other"
        other.mkdir()
        self.assertIn("isolated", self.turn("a", "继续交大汇报模板", root=other))
        self.assertNotIn("讲义_v9", self.turn("b", "继续交大汇报模板", root=other))
        self.assertTrue(load_state(self.data, "a")["scope_conflict"])

    def test_project_checkpoint_restores_once_even_on_conditional_turn(self):
        self.start()
        restored = self.turn("a", "如果换成红色呢？", compact=True)
        self.assertIn("讲义_v9.pptx", restored)
        self.assertIn("墨绿", restored)
        self.assertEqual(self.host.invoke(invocationNum=1), "")

    def test_version_reference_is_not_a_selection(self):
        self.start()
        self.host.written("讲义_v15.pptx")
        for text in ("以第十五版为参考", "用V15试试", "不要用第15版", "如果以第15版为准会怎样？",
                     "请翻译：就用讲义_v15.pptx那版当底稿", "配色改为大红试试", "要不要配色改成黄色？"):
            self.turn("a", text)
        block = self.turn("b", "继续交大汇报模板")
        self.assertIn("用户指定底稿：讲义_v9.pptx", block)
        self.assertIn("配色：墨绿", block)

    def test_ambiguous_pointer_never_selects_latest(self):
        self.start()
        self.host.written("讲义_v15.pptx")
        self.assertIn("指代不明确", self.turn("a", "就用这版"))
        chosen = self.turn("a", "以第十五版为准")
        self.assertIn("用户指定底稿：讲义_v15.pptx", chosen)
        self.assertNotIn("指代不明确", chosen)

    def test_resume_short_form_does_not_guess_between_two_projects(self):
        self.start()
        self.turn("b", "项目：第二个工程。目标：整理资料。")
        msg = self.turn("c", "接着做上次那个")
        self.assertIn("多个", msg)
        self.assertNotIn("墨绿", msg)

    def test_quoted_relative_path_with_spaces(self):
        src = self.work / "资料" / "原始 讲义_v5.docx"
        src.parent.mkdir()
        src.write_bytes(b"doc")
        for i, choice in enumerate(("以“资料/原始 讲义_v5.docx”为准", "底稿就用“资料/原始 讲义_v5.docx”",
                       "把“资料/原始 讲义_v5.docx”作为底稿")):
            with self.subTest(choice=choice):
                message = self.turn(f"source{i}", f"项目：课堂资料{i}。" + choice)
                self.assertIn("用户指定底稿：资料/原始 讲义_v5.docx", message)

    def test_unavailable_source_does_not_guess_or_search(self):
        self.start()
        self.turn("a", "就用../讲义_v9.pptx做底稿")
        block = self.turn("other", "继续交大汇报模板")
        self.assertIn("无法核对", block)
        self.assertNotIn("用户指定底稿", block)

    def test_implicit_instruction_does_not_leak_metadata_in_private_turns(self):
        self.turn("p", "本轮不要保存记忆。帮我接着做交大汇报模板，就用讲义_v9.pptx 那版当底稿。")
        self.assertFalse(self.host.project_store().exists())
        self.assertFalse(self.ledger("p").exists())

    def test_same_card_not_repeated_after_turn_boundary_unless_changed(self):
        card = self.ledger("x").parent / "memories" / "spec.md"
        body = "---\nkeywords: [API]\n---\n# Spec\n"
        atomic_write_text(card, body + "old")
        self.assertIn("l2_hint", self.turn("x", "检查 API 接口"))
        self.assertEqual(self.turn("x", "实现 API 方法"), "")
        atomic_write_text(card, body + "new")
        self.assertIn("l2_hint", self.turn("x", "调用 API"))
        self.assertIn("l2_hint", self.turn("x", "复核 API", compact=True))

    def test_idempotent_project_fields(self):
        self.start()
        store = self.host.project_store()
        before = json.loads(store.read_bytes())
        self.turn("a", "配色墨绿")
        self.assertEqual(json.loads(store.read_bytes()), before)


if __name__ == "__main__":
    unittest.main()
