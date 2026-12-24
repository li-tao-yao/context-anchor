"""Synthetic desktop callbacks. Real filesystem and locks, isolated plugin data."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import test_continuity as fixtures
import common
import ledger_sync
import stop_hook


class SilentLedger(unittest.TestCase):
    def setUp(self):
        self.host = fixtures.Continuity()
        self.host.setUp()
        self.addCleanup(self.host.doCleanups)
        self.work = self.host.work
        self.turn = self.host.turn
        self.write = self.host.written
        self.config = self.host.data / "config.json"
        self.ledger = self.host.home / "brain" / "main" / "memory_ledger.md"
        self.project = self.work / ".agents" / "context-anchor" / "memory_ledger.md"

    def state(self):
        return common.load_state(self.host.data, "main")

    def stop(self, **kwargs):
        payload = dict(self.host.payload, terminationReason="NO_TOOL_CALL", fullyIdle=True)
        self.assertEqual(stop_hook.process_hook({**payload, **kwargs}), {})

    def reply(self, text, **fields):
        log = Path(self.host.payload["transcriptPath"])
        rows = self.host.rows[self.host.payload["conversationId"]]
        row = dict(type="PLANNER_RESPONSE", status="DONE", step_index=len(rows), content=text)
        rows.append({**row, **fields})
        common.atomic_write_text(log, "\n".join(map(json.dumps, rows)) + "\n")

    def test_adaptive_mid_turn_init_and_single_related_followup(self):
        self.turn("main", "检查文档")
        self.write("first.py")
        self.write("second.py")
        self.assertIn("initialized", self.host.invoke(invocationNum=2))
        self.stop()
        raw = self.ledger.read_bytes()
        self.stop(terminationReason="model_stop")
        self.assertEqual(raw, self.ledger.read_bytes())
        for name in ("first.py", "second.py"):
            self.assertEqual(raw.count(name.encode()), 1)
        self.assertEqual(self.state()["workspace_edits_since_ledger_update"], 2)
        self.assertNotIn("receipt_edits", self.state())
        answer = self.turn("main", "继续")
        self.assertIn("ledger_followup", answer)
        self.assertIn("上轮可能", answer)
        self.assertIn("second.py", answer)
        self.assertNotIn("ledger_followup", self.host.invoke(invocationNum=1))
        self.assertNotIn("ledger_followup", self.turn("main", "继续"))

    def test_script_delivery_and_version_selection_are_separate(self):
        baseline = self.work / "底稿_v1.md"
        baseline.write_text("source")
        self.turn("main", "项目：讲义。底稿：底稿_v1.md。")
        exported = self.work / "讲义 v3.pdf"
        exported.write_bytes(b"fixture")
        self.reply(f"完成 [导出]({exported.as_uri()}) [无效](missing.pdf) NO_REPLY_COPY")
        self.stop()
        body = self.ledger.read_text("utf8")
        self.assertIn(exported.name, body)
        for text in ("NO_REPLY_COPY", "missing.pdf", str(self.work)):
            self.assertNotIn(text, body)
        project, = json.loads(self.host.project_store().read_bytes())["projects"].values()
        self.assertEqual(project["baseline"]["file"], baseline.name)
        self.assertEqual(project["versions"][-1]["file"], exported.name)
        self.assertTrue(common.load_registry(self.host.data)["conversations"][0]["hasLedger"])

    def test_confirmed_progress_uses_a_live_pointer_and_no_stale_value(self):
        self.turn("main", "确认进度：目录=已核对页码｜下一步检查索引")
        self.stop()
        body = self.ledger.read_text("utf8")
        self.assertIn("用户确认进度", body)
        self.assertIn("progress-", body)
        self.assertNotIn("已核对页码", body)
        self.assertIn("已核对页码", self.turn("main", "继续"))
        self.turn("other", "完成任务：目录")
        self.assertNotIn("已核对页码", self.turn("main", "继续", compact=True))

    def test_explicit_preference_and_correction_not_duplicated_in_ledger(self):
        for text in ("记住：封面配色=松绿", "更正：封面配色=冰蓝"):
            self.assertIn("preference_saved", self.turn("main", text))
            self.stop()
            self.assertFalse(self.ledger.exists())
        answer = self.turn("other", "我喜欢什么封面配色？")
        self.assertIn("冰蓝", answer)
        self.assertNotIn("松绿", answer)

    def test_deferred_semantics_are_one_shot_without_copying_a_conversation(self):
        self.turn("main", "比较两种算法")
        self.reply("技术结论与选型依据：DO_NOT_PERSIST_THE_ANSWER")
        self.stop()
        self.assertFalse(self.ledger.exists())
        self.assertNotIn("DO_NOT_PERSIST", json.dumps(self.state()))
        self.assertNotIn("ledger_followup", self.host.invoke(invocationNum=1))
        msg = self.turn("main", "继续")
        self.assertIn("上轮可能", msg)
        self.assertIn(str(self.ledger), msg)
        self.assertNotIn("DO_NOT_PERSIST", msg)
        self.assertNotIn("上轮可能", self.turn("main", "继续"))

    def test_followup_expires_on_unrelated_or_restricted_request(self):
        for i, prompt in enumerate(("谢谢", "只回复 OK", "继续，本轮不要保存记忆", "明天天气如何",
                                    "继续，API_KEY=synthetic-check", "项目：另一个课题。目标：校对术语。")):
            with self.subTest(prompt=prompt):
                cid = f"case-{i}"
                self.turn(cid, "分阶段核对数据")
                self.reply("选型依据已核对")
                self.stop()
                self.assertNotIn("ledger_followup", self.turn(cid, prompt))
                self.assertNotIn("ledger_followup", self.turn(cid, "继续"))

    def test_protected_content_and_failed_edits_leave_no_file_records(self):
        self.turn("main", "核对交付文件")
        self.write("failed.txt", success=False)
        self.write("credentials.json")
        self.write("signing.pem")
        self.write("敏感.txt", content="API_KEY=synthetic-check")
        self.write("outside.md", root=self.host.home)
        self.write("gone.txt").unlink()
        private = self.work / "group"
        private.mkdir()
        (private / ".codex-bridge-local-only").touch()
        self.write("private.txt", root=private)
        self.stop()
        self.assertFalse(self.ledger.exists())
        state = json.dumps(self.state(), ensure_ascii=False)
        for name in ("failed.txt", "credentials.json", "signing.pem", "敏感.txt", "outside.md", "private.txt"):
            self.assertNotIn(name, state)

    def test_sensitive_tool_output_cannot_be_reimported_by_a_link(self):
        self.turn("main", "项目：图册。目标：复核文件。")
        self.write("图册_v1.docx", content="API_KEY=synthetic-check")
        self.reply("本轮输出 [图册](图册_v1.docx)")
        self.stop()
        self.assertFalse(self.ledger.exists())
        self.assertNotIn("图册_v1", self.host.project_store().read_text("utf8"))
        self.assertNotIn("图册_v1", json.dumps(self.state(), ensure_ascii=False))
        self.turn("main", "检查下一页")
        self.write("图册_v2.docx")
        self.stop()
        self.assertIn("图册_v2", self.ledger.read_text("utf8"))

    def test_newer_tool_receipt_replaces_an_old_link_to_the_same_file(self):
        self.turn("main", "检查页面")
        self.write("index.html")
        self.reply("已附上 [网页](index.html)")
        self.stop()
        self.assertIn("仅核实存在", self.ledger.read_text("utf8"))
        self.turn("main", "修订页面")
        self.write("index.html", content="revision")
        self.stop()
        text = self.ledger.read_text("utf8")
        self.assertEqual(text.count("index.html"), 1)
        self.assertIn("工具写入", text)

    def test_checkpoint_and_plain_correction_defer_without_marking_a_review_done(self):
        common.atomic_write_text(self.ledger, common.DEFAULT_LEDGER_TEMPLATE + "用户笔记\n")
        self.turn("main", "检查资料", compact=True)
        self.write("notes.md")
        self.stop()
        self.assertFalse(self.state()["ledger_updated_after_checkpoint"])
        self.assertIn("ledger_followup", self.turn("main", "继续"))
        self.assertFalse(self.state()["ledger_updated_after_checkpoint"])
        self.turn("main", "更正，图例必须放在下方")
        self.stop()
        self.assertIn("ledger_followup", self.turn("main", "继续"))
        self.assertNotIn("图例必须", self.ledger.read_text("utf8"))

    def test_busy_project_ledger_is_skipped_and_other_hooks_still_work(self):
        common.atomic_write_text(self.project, common.DEFAULT_LEDGER_TEMPLATE)
        self.turn("main", "核对资料")
        self.write("result.txt")
        key = common.normalize_workspace_key([str(self.work)])
        with common.file_lock(self.host.data / "locks" / ("pin-" + common.sha256_text(key) + ".lock")):
            self.stop()
        self.assertEqual(self.project.read_text("utf8"), common.DEFAULT_LEDGER_TEMPLATE)
        self.turn("main", "检查新版")
        self.write("updated.txt")
        self.stop()
        self.assertIn("updated.txt", self.project.read_text("utf8"))
        self.assertNotIn("result.txt", self.project.read_text("utf8"))

    def test_private_subtree_and_missing_or_failed_writes_alone_do_not_create_ledger(self):
        self.turn("main", "复核文件")
        self.write("missing.txt").unlink()
        self.write("failed.txt", success=False)
        self.write("secret.key")
        self.write(".env")
        folder = self.work / "private"
        folder.mkdir()
        (folder / ".codex-bridge-local-only").touch()
        self.write("local.txt", root=folder)
        self.stop()
        self.assertFalse(self.ledger.exists())

    def test_no_sync_on_cancel_privacy_fork_optout_or_disabled(self):
        for i, (prompt, config, fields) in enumerate((
                ("核实附件", {}, {"terminationReason": "USER_CANCELED"}),
                ("核实附件", {}, {"continuationActive": True}),
                ("核实附件", {}, {"fullyIdle": False}),
                ("本轮不要保存记忆", {}, {}),
                ("只回复 OK", {}, {}),
                ("检查 API_KEY=synthetic-check", {}, {}),
                ("核实附件", {"auto_start": False}, {}),
                ("核实附件", {"enable_stop_review": False}, {}),
                ("核实附件", {}, {"isSubagent": True}),
                ("核实附件", {}, {"parentConversationId": "parent"}),
        )):
            with self.subTest(i=i):
                common.atomic_write_json(self.config, config)
                cid = f"quiet-{i}"
                self.turn(cid, prompt)
                self.write("result.txt")
                self.stop(**fields)
                self.assertFalse((self.ledger.parent.parent / cid / self.ledger.name).exists())

    def test_delayed_or_private_reply_cannot_backfill_files(self):
        self.turn("main", "核实附件")
        self.write("result.txt")
        self.reply("保密内容 [文件](result.txt)")
        self.stop()
        self.assertFalse(self.ledger.exists())
        self.turn("main", "继续处理附件")
        self.write("second.txt")
        log = Path(self.host.payload["transcriptPath"])
        common.atomic_write_text(log, json.dumps(self.host.rows["main"][0]))
        self.stop()
        self.assertFalse(self.ledger.exists())

    def test_concurrent_stops_on_shared_pinned_ledger_merge_both_receipts(self):
        common.atomic_write_text(self.project, common.DEFAULT_LEDGER_TEMPLATE + "保留手写内容\n")
        events = []
        for cid in ("left", "right"):
            self.turn(cid, "校对文件")
            self.write(cid + ".md")
            events.append(dict(self.host.payload, terminationReason="model_stop", fullyIdle=True))
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(stop_hook.process_hook, events * 2)), [{}] * 4)
        text = self.project.read_text("utf8")
        for phrase in ("left.md", "right.md", "保留手写内容", ledger_sync._END):
            self.assertEqual(text.count(phrase), 1)
        self.assertFalse((self.project.parent / "memory_ledger.md.lock").exists())

    def test_manual_edit_before_stop_and_tampered_block_are_preserved(self):
        self.turn("main", "分阶段核实")
        self.write("one.py")
        changed = self.ledger.read_bytes() + b"manual revision\n"
        self.ledger.write_bytes(changed)
        self.stop()
        self.assertEqual(self.ledger.read_bytes(), changed)
        self.turn("main", "接着做")
        self.write("two.py")
        self.stop()
        changed = self.ledger.read_bytes().replace(b"two.py", b"my-note.md")
        self.assertIn(b"my-note.md", changed)
        self.ledger.write_bytes(changed)
        self.turn("main", "再检查")
        self.write("third.py")
        self.stop()
        self.assertEqual(self.ledger.read_bytes(), changed)

    def test_concurrent_editor_wins_even_after_merge_started(self):
        for i, existing in enumerate((False, True)):
            with self.subTest(existing=existing):
                cid = f"race-{i}"
                path = self.ledger.parent.parent / cid / self.ledger.name
                self.turn(cid, "分阶段校验" if existing else "检查资料")
                self.write("draft.py")
                def intervene(target, text, **options):
                    target.write_bytes(b"concurrent edit")
                    common.atomic_write_text(target, text, **options)
                with patch.object(ledger_sync, "atomic_write_text", side_effect=intervene) as writer:
                    self.stop()
                    writer.assert_called_once()
                self.assertEqual(path.read_bytes(), b"concurrent edit")

    def test_limits_preserve_bom_line_endings_manual_sections_and_l2_index(self):
        manual = "\ufeff" + common.DEFAULT_LEDGER_TEMPLATE + "手写\n" + common.L2_INDEX_START + "\nindex\n" + common.L2_INDEX_END + "\n"
        raw = manual.replace("\n", "\r\n").encode()
        self.ledger.parent.mkdir(parents=True)
        self.ledger.write_bytes(raw)
        for i in range(10):
            self.turn("main", f"检查第{i}份")
            self.write(f"figure{i}.png")
            self.stop()
        result = self.ledger.read_bytes()
        base, rows = ledger_sync._split(result.decode())
        self.assertEqual(base.encode(), raw)
        self.assertEqual(len(rows), 6)
        self.assertIn("figure9.png", rows[0])
        self.assertNotIn(b"figure0.png", result)
        common.atomic_write_json(self.config, {"max_lines": 10})
        self.turn("main", "检查行数")
        self.write("extra.txt")
        self.stop()
        self.assertEqual(self.ledger.read_bytes(), result)

    def test_model_ledger_write_pause_and_linked_ledger_block_automatic_merge(self):
        for i, kind in enumerate(("posted", "paused", "hardlink")):
            with self.subTest(kind=kind):
                cid = f"protected-{i}"
                self.turn(cid, "分阶段校验")
                path = self.ledger.parent.parent / cid / self.ledger.name
                self.write("draft.md")
                if kind == "posted":
                    self.write(path.name, root=path.parent, content=common.DEFAULT_LEDGER_TEMPLATE)
                elif kind == "paused":
                    common.atomic_write_text(path, "<!-- context-anchor: paused -->\n" + common.DEFAULT_LEDGER_TEMPLATE)
                else:
                    os.link(path, self.work / "linked.md")
                raw = path.read_bytes()
                self.stop()
                self.assertEqual(path.read_bytes(), raw)


if __name__ == "__main__":
    unittest.main()
