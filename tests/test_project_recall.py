"""Regression cases shared with the lightweight Codex workflow."""
import json
import unittest

import test_continuity as fixtures


class ProjectRecall(unittest.TestCase):
    def setUp(self):
        self.host = fixtures.Continuity()
        self.host.setUp()
        self.addCleanup(self.host.doCleanups)
        self.turn = self.host.turn
        self.path = self.host.work / "样册_v9.md"
        self.path.write_text("baseline", encoding="utf8")

    def begin(self):
        return self.turn("writer", "帮我接着做青岫样册，就用样册_v9.md 那版当底稿。"
                         "发布色号是 #436A59。核对编号为 QA-7N2K-583。下一步是核对第七页。")

    def project(self):
        return next(iter(json.loads(self.host.project_store().read_text("utf8"))["projects"].values()))

    def test_short_snapshot_and_cold_recall(self):
        first = self.begin()
        self.assertNotIn("workspace_memories_dir", first)
        msg = self.turn("other", "帮我接着做青岫样册，不要查询历史会话。")
        for text in ("样册_v9.md", "色号：#436A59", "核对编号：QA-7N2K-583", "核对第七页"):
            self.assertIn(text, msg)
        self.assertEqual(self.project()["constraints"], [])

    def test_named_question_requires_exact_subject(self):
        self.begin()
        for i, prompt in enumerate(("上次青岫样册的色号是什么？", "青岫样册上次定的底稿是哪版？",
                                    "你还记得上次的青岫样册吗？")):
            self.assertIn("QA-7N2K", self.turn(f"exact{i}", prompt), prompt)
        self.assertNotIn("QA-7N2K", self.turn("wrong", "上次青岫的色号是什么？"))

    def test_leading_no_chat_history_does_not_block_project_or_create_a_ledger(self):
        self.begin()
        reply = self.turn("new", "/plan 不要查询历史会话。继续青岫样册。核对编号改为 AX-721。")
        self.assertIn("AX-721", reply)
        self.assertIn("样册_v9.md", reply)
        self.assertNotIn("workspace_memories_dir", reply)
        self.assertFalse((self.host.home/"brain"/"new"/"memory_ledger.md").exists())

    def test_unpunctuated_queries_leave_the_project_intact(self):
        self.begin()
        before = self.project()
        for prompt in ("核对编号是啥", "配色：什么颜色来着", "底稿：是哪一版", "下一步：做什么来着"):
            self.turn("writer", prompt)
            self.assertEqual(before, self.project(), prompt)

    def test_natural_lookups_after_filtering_restrictions(self):
        self.begin()
        for i, prompt in enumerate(("不要查询历史会话。帮我接着做青岫样册。",
                                    "青岫样册的核对编号是啥", "帮我把上次那份青岫样册接着做完")):
            self.assertIn("QA-7N2K-583", self.turn(f"cold{i}", prompt), prompt)

    def test_additional_recall_vetoes(self):
        self.begin()
        before = self.project()
        for veto in ("不要调取之前的记忆", "别启用记忆", "不要用项目记忆", "don't read memories"):
            self.assertFalse(self.turn("writer", f"继续青岫样册。{veto}。核对编号改为 AX-721。"))
            self.assertEqual(before, self.project())

    def test_color_aliases_do_not_leave_stale_choices(self):
        self.begin()
        self.turn("writer", "配色改成朱红。")
        self.turn("writer", "把颜色改成深蓝。")
        self.turn("writer", "核对编号更新为 BX-883。")
        other = self.turn("read", "继续青岫样册")
        self.assertIn("配色：深蓝", other)
        self.assertIn("BX-883", other)
        self.assertNotIn("朱红", other)
        self.assertNotIn("QA-7N2K", other)

    def test_field_withdrawal(self):
        self.begin()
        self.turn("writer", "撤销核对编号。取消下一步。")
        msg = self.turn("read", "继续青岫样册")
        self.assertIn("样册_v9", msg)
        self.assertNotIn("QA-7N2K", msg)
        self.assertNotIn("核对第七页", msg)

    def test_trial_at_end_protects_existing_choice(self):
        self.begin()
        before = self.host.project_store().read_bytes()
        self.turn("writer", "色号改为#AA8899，只是试一下。")
        self.assertEqual(self.host.project_store().read_bytes(), before)

    def test_no_recall_also_blocks_tracking(self):
        self.begin()
        before = self.host.project_store().read_bytes()
        self.assertFalse(self.turn("writer", "继续青岫样册，但不要读取项目记忆。色号改成#ABCD33。"))
        self.host.written("新版本_v15.md")
        self.assertEqual(self.host.project_store().read_bytes(), before)

    def test_repeat_is_silent_until_file_changes(self):
        self.begin()
        self.assertIn("样册_v9", self.turn("other", "继续青岫样册"))
        self.assertEqual(self.turn("other", "继续青岫样册"), "")
        self.path.write_text("changed", encoding="utf8")
        self.assertIn("已变化", self.turn("other", "继续青岫样册"))

    def test_compact_after_repeated_resume(self):
        self.begin()
        self.assertIn("青岫样册", self.turn("other", "继续青岫样册"))
        self.assertFalse(self.turn("other", "继续青岫样册"))
        self.assertIn("QA-7N2K", self.turn("other", "继续青岫样册", compact=True))
        self.assertFalse(self.host.invoke(invocationNum=1))

    def test_explicit_decision_preserved_and_scope_unchanged(self):
        msg = self.turn("task", "项目：制图。正式决定采用矢量图。项目代号为 松林-03。")
        self.assertIn("方案：矢量图", msg)
        self.assertIn("项目代号：松林-03", msg)

    def test_disabled_external_index(self):
        folder = self.host.work / ".engramory-memory"
        folder.mkdir()
        (folder/"MEMORY.md").write_text("- [B](b.md) — external_unique", encoding="utf8")
        (folder/"b.md").write_text("external_unique", encoding="utf8")
        self.assertNotIn("external_unique", self.turn("other", "继续 external_unique"))

    def test_mixed_titles_do_not_rebind(self):
        self.begin()
        before = self.host.project_store().read_bytes()
        self.turn("writer", "项目：青岫样册。项目：另一个主题。色号改成#AAAA44。")
        self.host.written("另一个主题_v7.pptx")
        self.assertEqual(self.host.project_store().read_bytes(), before)

    def test_private_workspace_is_still_protected(self):
        (self.host.work / ".codex-bridge-local-only").touch()
        self.assertNotIn("QA-7N2K", self.begin())
        self.assertFalse(self.host.project_store().exists())


if __name__ == "__main__":
    unittest.main()
