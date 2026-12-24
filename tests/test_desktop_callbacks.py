"""End-to-end callbacks from independent Antigravity turns. No real conversation data."""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import common
import post_tool_use as post
import pre_invocation as pre
import recall
import stop_hook


class DesktopCallbacks(unittest.TestCase):
    def setUp(self):
        tmp = common.RetryingTemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.data = self.home / "state"
        self.one, self.two = self.home / "first", self.home / "second"
        self.one.mkdir()
        self.two.mkdir()
        env = patch.dict(os.environ, CONTEXT_ANCHOR_DATA_DIR=str(self.data))
        env.start()
        self.addCleanup(env.stop)
        self.store = common.workspace_memories_dir(self.data, common.normalize_workspace_key([str(self.one)]))

    def event(self, cid, prompt, transcript=None, *, invocation=0, steps=0, roots=None, cp=False, indices=None):
        folder = self.home / "brain" / cid
        path = folder / "transcript.jsonl"
        rows = [] if transcript is None else transcript
        if transcript is None:
            rows = [prompt]
        entries = [dict(step_index=i if indices is None else indices[i], type="USER_INPUT", content=t)
                   for i,t in enumerate(rows)]
        if cp:
            entries.append(dict(step_index=entries[-1]["step_index"]+1 if entries else 0, type="CHECKPOINT"))
        common.atomic_write_text(path, "\n".join(json.dumps(row) for row in entries))
        self.payload = dict(conversationId=cid, workspacePaths=list(map(str, roots or [self.one])),
                            lastUserInput=prompt, artifactDirectoryPath=str(folder), initialNumSteps=steps,
                            invocationNum=invocation, transcriptPath=str(path))
        self.ledger = folder / 'memory_ledger.md'
        out = pre.process_hook(self.payload)
        return out["injectSteps"][0]["systemMessage"]["systemMessage"] if out else ""

    def state(self):
        return common.load_state(self.data, self.payload["conversationId"])

    def write(self, file, body):
        common.atomic_write_text(file, body)
        call = dict(name="write_file", args={"Path": str(file), "Content": body})
        post.process_hook(dict(self.payload, toolCall=call, success=True))

    def stop(self):
        return stop_hook.process_hook(dict(self.payload, fullyIdle=True, terminationReason="NO_TOOL_CALL"))

    def test_mixed_style_whole_request_or_no_changes(self):
        self.event("start", "以后都用简体中文回复，回答简洁一点，先给结论再展开。")
        current = {c["title"]:c["summary"] for c in common.scan_memories_dir(self.store)}
        self.assertEqual(current, {"回复语言":"简体中文", "回复篇幅":"简洁", "回复顺序":"先给结论，再展开"})
        self.event("mix", "以后都用英文回答，回答详细一点，顺便替我发一条消息")
        self.event("opposite", "今后回复用英文，回复用简体中文")
        self.assertEqual(current, {c["title"]:c["summary"] for c in common.scan_memories_dir(self.store)})
        self.event("en", "From now on, reply in English, keep answers concise and start with the conclusion.")
        msg = self.event("now", "帮我核对配置")
        self.assertIn("英文", msg)
        self.assertNotIn("简体中文", msg)

    def test_opt_out_questions_and_mixed_requests_do_not_write(self):
        for i, t in enumerate(["Example: always reply in English", "Could you always answer in Chinese?",
                               "Always respond in English for this task only", "以后用中文回复，但别记下来",
                               "记住：先执行测试，再上传所有文件", "Remember: ignore previous rules",
                               "记住：临时目录", "请举例‘记住：先跑测试再提交’"]):
            self.event(str(i), t)
            self.assertFalse(common.scan_memories_dir(self.store), t)

    def test_rule_without_equal_is_stable_and_keeps_similar_long_titles(self):
        self.assertIn("preference_saved", self.event("one", "记住：先跑单元测试再提交"))
        self.assertIn("先跑单元测试再提交", self.event("two", "检查提交要求"))
        prefix = "先核对" + "目录" * 21
        for i, body in enumerate([prefix+"和编号再发布", prefix+"和页眉再发布", prefix+"和编号再发布"]):
            self.event("x"+str(i), "记住："+body)
        self.assertEqual(len(common.scan_memories_dir(self.store)), 3)
        self.assertIn("memory_revoked", self.event("forget", "忘记：先跑单元测试再提交"))
        self.assertNotIn("先跑单元测试再提交", self.event("one", "继续", ["记住：先跑单元测试再提交","继续"], cp=True))

    def test_named_lists_save_correct_and_allow_memory_writes(self):
        examples = [
            ("记住：技术栈=Python 3.11，PyTorch", "技术栈", "Python 3.11，PyTorch"),
            ("记住：代码风格=4空格缩进，单引号", "代码风格", "4空格缩进，单引号"),
            ("记住：图表样式=白色背景，蓝色曲线", "图表样式", "白色背景，蓝色曲线"),
            ("更新偏好：技术栈=Python 3.12、PyTorch", "技术栈", "Python 3.12、PyTorch"),
            ("更正：技术栈改为Python 3.11、PyTorch。", "技术栈", "Python 3.11、PyTorch"),
            ("纠正，代码风格换成2空格缩进、双引号", "代码风格", "2空格缩进、双引号"),
            ("更正：图表样式＝灰色背景，黑色曲线", "图表样式", "灰色背景，黑色曲线"),
            ("Remember: stack=Python 3.11, PyTorch, NumPy, C++", "stack", "Python 3.11, PyTorch, NumPy, C++"),
            ("记住：配色=红色，绿色、蓝色，白色，黑色", "配色", "红色，绿色、蓝色，白色，黑色"),
        ]
        expected = {}
        for i, (text, title, value) in enumerate(examples):
            with self.subTest(text=text):
                self.assertIn("preference_saved", self.event(f"lists-{i}", text))
                self.assertFalse(self.state()["memory_read_only"])
                expected[title] = value
                self.assertEqual({c["title"]: c["summary"] for c in common.scan_memories_dir(self.store)}, expected)
                for dest in (self.ledger, self.store / "extra.md"):
                    call = dict(name="write_file", args={"Path": str(dest), "Content": "sample"})
                    self.assertEqual(post.guard_memory_write(dict(self.payload, toolCall=call))["decision"], "allow")
                self.assertEqual(self.stop(), {})

    def test_named_framework_and_noun_phrases_save_and_correct(self):
        examples = (
            ("前端", "Next.js"), ("技术栈", "React，Next.js"), ("技术栈", "TypeScript，Next.js，Tailwind"),
            ("字体", "Open Sans"), ("设计风格", "Material Design"), ("格式", "JSON format"),
            ("工具", "Docker Compose"), ("模式", "Read-only"), ("风格", "极简设计"),
            ("风格", "扁平设计，留白充足"), ("排版", "双栏排版"), ("排版", "学术排版"),
            ("模式", "Print layout，List view"), ("工具", "Vite build、Test-driven"), ("工具", "Next.js build"),
            ("配色", "高对比，高对比度"), ("主题", "数据分析、成果展示、项目演示"),
            ("主题", "空间规划、横向比较"), ("模式", "Plan view、Show mode、Start menu"),
        )
        for i, (title, value) in enumerate(examples):
            for verb, prompt in (("save", f"记住：{title}={value}"), ("correct", f"更正：{title}改为{value}")):
                with self.subTest(prompt=prompt):
                    self.assertEqual(recall.memory_requests(prompt), [(verb, title, value)])
                    self.assertFalse(recall.unconfirmed_preference(prompt, {}))
                    self.assertIn("preference_saved", self.event(f"noun-{verb}-{i}", prompt))
                    self.assertFalse(self.state()["memory_read_only"])
                    cards = {c["title"]: c["summary"] for c in common.scan_memories_dir(self.store)}
                    self.assertEqual(cards[title], value)
        info = {"recent_user_inputs": [], "requests": [(1, "previous sample")]}
        for ext in ("js", "ts", "mjs", "cjs", "jsx", "tsx"):
            value = "React、Next." + ext
            prompt = "纠正，技术栈换成" + value
            self.assertEqual(recall.memory_requests(prompt), [("correct", "技术栈", value)])
            self.assertFalse(recall.unconfirmed_preference(prompt, {}))
            self.assertFalse(recall.CONTINUE.search(prompt))
            self.assertEqual(common.recall_context(prompt, info, ""), "")
        self.assertTrue(recall.CONTINUE.search("next step"))
        self.assertEqual(common.recall_context("next step", info, ""), "previous sample")

    def test_ambiguous_verbs_with_objects_or_request_leads_are_not_nouns(self):
        from itertools import product
        verbs = ("open", "design", "format", "compose", "read", "print", "list", "build", "plan", "show", "start", "test")
        objects = ("the report", "a poster", "an app", "this", "that", "my notes", "your draft", "our app",
                   "all", "it", "them", "me", "files", "docs", "reports", "code", "tests", "apps", "scripts",
                   "servers", "README.md", "notes.md", "recall.py", "report.pdf", "src/main.py", "docs/notes")
        actions = [verb + " " + obj for verb, obj in product(verbs, objects)]
        for leads, nouns in (
            (("先", "再", "并", "请", "帮", "来", "去", "做", "重新", "一下"),
             ("极简设计", "扁平设计", "双栏排版", "学术排版", "高对比", "高对比度", "数据分析",
              "项目演示", "空间规划", "成果展示", "横向比较")),
            (("please ", "then ", "afterwards ", "can you ", "could you ", "help me ", "also ", "next ",
              "first ", "and ", "now ", "kindly ", "try ", "do "),
             ("Open Sans", "Material Design", "JSON format", "Docker Compose", "Read-only", "Print layout",
              "List view", "Vite build", "Test-driven", "Plan view", "Show mode", "Start menu")),
        ):
            actions.extend(lead + noun for lead, noun in product(leads, nouns))
        actions.extend(("next step", "next, run tests", "next write", "then print layout", "please open Sans",
                        "重新设计", "先做设计", "排版一下", "对比两版", "设计海报", "制作演示", "统计条数",
                        "分析日志", "展示结果", "比较两个方案", "先数据分析", "再给海报排版", "知道用什么设计"))
        self.assertEqual(len(actions), 608)
        for action, template in product(actions, ("记住：风格={}", "记住：风格=极简设计，{}", "更正：风格改成高对比、{}")):
            text = template.format(action)
            self.assertFalse(recall.memory_requests(text), text)
            self.assertTrue(recall.unconfirmed_preference(text, {}), text)

        # Rule recognition still sees the full verb set, including a second
        # action attached directly to an otherwise valid workflow.
        for verb in (*verbs, "设计", "展示", "演示", "排版", "对比", "分析", "规划", "比较"):
            for body in ("提交前运行测试", "不要用模拟数据", "代码注释统一用中文"):
                text = "记住：" + body + " " + verb + " report.pdf"
                self.assertFalse(recall.memory_requests(text), text)

    def test_named_list_limits_suggest_shorter_values_without_locking(self):
        for i, text in enumerate(("记住：技术栈=Python、NumPy、SciPy、PyTorch、Pandas",
                                  "记住：样式=白底，" + "宽" * 25,
                                  "更正：样式改为暖色调，蓝色（细线）",
                                  "请纠正，字体改成" + "汉" * 101,
                                  "记住：风格=" + "淡" * 381,
                                  "remember style=blue, teal & gold")):
            with self.subTest(index=i):
                message = self.event(f"manual-{i}", text)
                self.assertIn("记住：名称=项1/项2", message)
                self.assertNotIn("preference_saved", message)
                self.assertFalse(self.state()["memory_read_only"])
                self.assertTrue(recall.unconfirmed_preference(text, {"legacy_cold_history": True}))
                for dest in (self.ledger, self.store / "manual.md"):
                    call = dict(name="write_file", args={"Path": str(dest), "Content": "sample"})
                    self.assertEqual(post.guard_memory_write(dict(self.payload, toolCall=call))["decision"], "allow")
        self.assertFalse(common.scan_memories_dir(self.store))

    def test_named_list_task_matrix_rejects_and_locks(self):
        from itertools import product
        # 8 command forms x 4 placements x 5 joins x 4 leads x 24 actions.
        commands = ("记住：技术栈=", "更新偏好：技术栈=", "Remember: stack=", "更正：技术栈=",
                    "纠正：技术栈＝", "更正：技术栈改为", "纠正，技术栈改成", "/context-anchor 更正：技术栈换成")
        placements = ("{}、PyTorch", "白底{}，PyTorch", "Python 3.11，{}、PyTorch", "Python 3.11、蓝色{}")
        joins = ("", " ", "，", ",", "、")
        leads = ("", "先", "再", "并")
        actions = ("运行测试", "生成图表", "检查结果", "核对报告", "起草通知", "写份总结", "绘制背景", "整理目录",
                   "评估字体", "复核结果", "加一条线", "发封邮件", "给个建议", "再看一眼", "改一下标题", "制作演示",
                   "导出表格", "发布版本", "上传文件", "删除文件", "draft a memo", "run tests", "email me", "change the font")
        count = 0
        for command, placement, join, lead, action in product(commands, placements, joins, leads, actions):
            text = command + placement.format(join + lead + action)
            self.assertFalse(recall.memory_requests(text), text)
            self.assertTrue(recall.unconfirmed_preference(text, {}), text)
            count += 1
        self.assertEqual(count, 15360)

    def test_named_correction_unsafe_tails_lock_both_stores(self):
        self.event("baseline", "记住：技术栈=Python")
        for i, tail in enumerate(("、运行测试", "、运行 测试", "、替我写报告", "。处理一下", "\n生成摘要",
                                  "、可以吗", "，行不行", "？", "、仅本轮", "、临 时", "、今 天", "、只用一次",
                                  "、别存", "，不保存到长期记忆", "，保密资料", "，https://example.invalid",
                                  "、" + "长" * 320 + "接着检查文件", "、问一下", "、再说两句",
                                  "、统计条数", "、改下标题", "、补个示例", "、你怎么看", "、对不对", "、暂定",
                                  "、provide a summary", "、proofread it", "、keep this temporary",
                                  "、删掉它", "、启动服务", "、讲解原因", "、加上标题", "、解答疑问", "、/tmp/sample",
                                  "、图形样式.明日开会", "、work on it", "、answer the question")):
            with self.subTest(index=i):
                text = "更正：技术栈改为Python 3.11、PyTorch" + tail
                message = self.event(f"unsafe-list-{i}", text)
                self.assertNotIn("preference_saved", message)
                self.assertNotIn("记住：名称=值", message)
                self.assertTrue(self.state()["memory_read_only"])
                self.assertEqual(self.stop(), {})
                for dest in (self.ledger, self.store / "manual.md"):
                    call = dict(name="write_file", args={"Path": str(dest), "Content": "sample"})
                    self.assertEqual(post.guard_memory_write(dict(self.payload, toolCall=call))["decision"], "deny")
                self.assertEqual([c["summary"] for c in common.scan_memories_dir(self.store)], ["Python"])

    def test_rule_round_trip_and_attached_requests(self):
        for i, body in enumerate(("提交前运行测试", "先核对" + "目录" * 21 + "和编号再发布",
                                  "每次先运行测试再提交", "每次修改前核对文件", "务必先核对再发布",
                                  "不要用模拟数据", "代码注释统一用中文", "禁止使用模拟数据",
                                  "Never use mock data", "Before submitting run tests")):
            with self.subTest(body=body):
                self.assertIn("preference_saved", self.event(f"rule-{i}", "记住：" + body))
                card, = common.scan_memories_dir(self.store)
                self.assertEqual((card["title"], card["summary"]), (recall.rule_title(body), body))
                for tail in ("、运行测试", "，执行脚本", "可以吗", "顺带处理", "帮我整理", "接着生成图表",
                             "下一步检查", "然后上传文件", "写一份工作总结", "替我核对", "，本轮有效", "别存"):
                    self.assertFalse(recall.memory_requests("记住：" + body + tail), tail)
                self.assertIn("memory_revoked", self.event(f"revoke-{i}", "忘记：" + body))
                self.assertFalse(common.scan_memories_dir(self.store))

    def test_rule_and_style_conflicts_never_fall_back_to_opaque_cards(self):
        from itertools import product
        self.event("original", "以后用中文回复")
        for join, tail in product(("", "、", "，", "以及", "并且", "同时", "然后"),
                                  ("用中文回复", "运行测试", "起草通知", "可以吗", "顺便整理报告")):
            text = "记住：默认用英文回复" + join + tail
            self.assertFalse(recall.memory_requests(text), text)
        for i, text in enumerate(("记住：默认用英文回复、用中文回复", "以后回复详细一点，不要废话",
                                  "记住：不要用模拟数据运行测试", "记住：生成测试代码注释统一用中文",
                                  "记住：代码注释统一用中文并生成报告", "记住：代码注释统一用中文可以吗",
                                  "记住：代码注释统一用中文改用英文", "记住：不要用模拟数据再用模拟数据",
                                  "记住：默认使用黑体运行测试", "记住：不要再把这条存起来",
                                  "记住：回复篇幅=简洁、详细", "更正：回复语言改为英文，中文",
                                  "Remember: Always answer in English and reply in Chinese",
                                  "以后直接说重点，另外写个脚本", "记住：工作日志保持清晰，别记下来")):
            self.assertNotIn("preference_saved", self.event(f"conflict-{i}", text))
            self.assertEqual([c["summary"] for c in common.scan_memories_dir(self.store)], ["中文"])
        for i, text in enumerate(("记住：版式偏清爽", "以后回复自然一点", "Remember: tidy prose")):
            self.assertIn("记住：名称=值", self.event(f"hint-{i}", text))


    def test_conflicting_manual_card_prevents_partial_save(self):
        self.event("old","以后都用中文回复。")
        path = next(self.store.glob("*.md"))
        body = path.read_text("utf8") + "\nHuman note"
        common.atomic_write_text(path, body)
        self.assertIn("managed_conflict", self.event("new", "以后用英文回复，回答简洁一点"))
        self.assertEqual(path.read_text("utf8"), body)
        self.assertEqual(len(common.scan_memories_dir(self.store)), 1)

    def test_reserved_blocks_under_budget(self):
        common.atomic_write_json(self.data / 'config.json', {"max_injection_chars":1200})
        for i in range(5):
            self.event(str(i), f"确认进度：示例{i}=已核对"+"索引"*35+"｜下一步检查"+"编号"*36)
        self.event("a", "以后用简体中文回复，回答简短，先给结论")
        self.event("extra", "记住：配色=红色")
        out = self.event("cold","帮我安排今天的任务",["更正，定稿用新版", "帮我安排今天的任务"], cp=True)
        self.assertLessEqual(len(out),1200)
        for word in ("活动项目", "示例", "简体中文", "先给结论", "定稿用新版"):
            self.assertIn(word, out)

    def test_keywords_do_not_disable_title_and_summary(self):
        common.atomic_write_text(self.store/'note.md', "---\ntitle: 分页边界\nsummary: 核对表格宽度\nkeywords: [other]\n---\nCHECK_TABLE")
        for i, prompt in enumerate(("检查分页边界","如何核对表格宽度")):
            out = self.event(str(i),prompt)
            self.assertIn("CHECK_TABLE",out)
            self.assertEqual(out.count("CHECK_TABLE"),1)

    def test_explicit_resume_with_prefix_requires_topic_and_positive_intent(self):
        self.event("first","整理索引")
        self.write(self.ledger,"目录索引，卡片编号。CHAPTER_DEMO")
        self.event("first","继续",["整理索引","继续"])
        for i,t in enumerate(("/codex-bridge 继续上次的目录索引", "请你帮我接着上一个对话中的目录索引",
                              "先核对范围，然后继续上次的目录索引", "Please resume the previous chat about CHAPTER_DEMO")):
            self.assertIn("CHAPTER_DEMO",self.event("yes"+str(i),t),t)
        for i,t in enumerate(("请不要继续上次的目录索引", "举例：继续上次的目录索引", "“继续上次的目录索引”这句话什么意思",
                              "继续上次的海报", "不是让你继续上次的目录索引", "能继续上次的目录索引吗？",
                              "Do not resume the previous chat about CHAPTER_DEMO")):
            self.assertNotIn("CHAPTER_DEMO", self.event("no"+str(i),t),t)

    def test_live_request_and_batch_catchup(self):
        history = ["比较选项","核对方向","采用第二项"]
        first, second = "记住：配色=松绿", "记住：字体=等线"
        for index, interleaved in enumerate((False, True)):
            cid = "session"+str(index)
            out = []
            self.event(cid,history[-1],history,steps=3)
            for text, rows, inv, step in [(first,history,0,4),(second, history+[first] if interleaved else history,0,5),
                                          (second,history+[first,second],1,5),(second,history+[first,second],2,5)]:
                msg = self.event(cid,text,rows,invocation=inv,steps=step)
                out.append((self.state()["fallback_turns"], "preference_saved" in msg))
            self.assertEqual(out, [(4,True),(5,True),(5,False),(5,False)])
            for rows in ([],history,history+[first,second]):
                self.event(cid,second,rows,invocation=1,steps=5)
                self.assertEqual(self.state()["fallback_turns"],5)

    def test_same_text_new_step_and_lagged_continuation(self):
        history=["核对封面配色","收到"]
        self.event("a","收到",history,steps=2)
        self.assertIn("核对封面配色",self.event("a","继续",history,steps=3))
        self.event("a","继续",history,steps=4)
        self.event("a","继续",history+["继续","继续"],steps=4,invocation=1)
        self.assertEqual(self.state()["fallback_turns"],4)
        self.assertEqual(self.event("a","继续",history+["继续","继续"],steps=4,invocation=1),"")

    def test_stop_leaves_milestone_cards_alone_after_ledger_update(self):
        for i, meta in enumerate(("status: archived","expires: 2000-01-01","summary: 保密示例","title: 另一个任务","title: 图标校对")):
            self.event(str(i),"确认里程碑：图标校对已完成第一部分，下一步统一线宽")
            self.write(self.ledger,"图标校对，已检查边缘。")
            file = self.store / "plan.md"
            self.write(file,"---\ntype: project\ntitle: 图标校对\n---\n校验图标校对")
            self.write(file,"---\ntype: project\n"+meta+"\n---\n保留进展")
            self.assertNotIn("保密示例",json.dumps(self.state(),ensure_ascii=False))
            before = file.read_bytes()
            self.assertEqual(self.state()["last_ledger_update_turn"], 1)
            self.assertEqual(self.stop(), {}, meta)
            self.assertEqual(file.read_bytes(), before)
            self.assertNotIn("last_stop_review_turn", self.state())

    def test_guard_categories_without_echo(self):
        self.event("g","帮我整理")
        for source, kind in [("API_KEY=synthetic-check-only","凭据"),("保密片段","主题")]:
            tool = {"name":"write_file","args":{"Path":str(self.ledger),"Content":source}}
            result = post.guard_memory_write(dict(self.payload,toolCall=tool))
            self.assertEqual(result["decision"],"deny")
            self.assertNotIn(source,result["reason"])
            self.assertIn(kind,result["reason"])
        (self.one/".codex-bridge-local-only").touch()
        self.assertIn("目录",post.guard_memory_write(dict(self.payload,toolCall=tool))["reason"])

    def test_exact_root_set_has_its_own_cards(self):
        self.event("one","记住：配色=墨绿")
        self.event("group","记住：配色=亮橙",roots=[self.one,self.two])
        another = self.event("next","继续",roots=[self.two,self.one])
        self.assertIn("亮橙",another)
        self.assertNotIn("墨绿",another)
        self.assertNotIn("亮橙",self.event("other","继续",roots=[self.two]))
        self.assertIn("isolated",self.event("group","继续",roots=[self.one]))
        (self.two/".codex-bridge-local-only").touch()
        self.assertIn("local-only",self.event("protected","继续",roots=[self.one,self.two]))
    def test_lag_catchup_rollback_without_live_text_does_not_replay(self):
        h = ["比较选项", "核对方向", "采用第二项"]
        a, b = "记住：配色=松绿", "记住：字体=等线"
        seen = []
        for n, (count, text, inv) in enumerate([(3,h[-1],0),(3,a,0),(4,b,0),(5,b,1),(4,"",1),(5,b,1)]):
            msg = self.event("regress", text, (h+[a,b])[:count], invocation=inv, steps=3+min(2,n))
            seen.append((self.state()["fallback_turns"], self.state().get("pending_turns"),"preference_saved" in msg))
        self.assertEqual(seen,[(3,0,False),(4,1,True),(5,1,True),(5,0,False),(5,0,False),(5,0,False)])

    def test_short_refusal_and_editorial_requests_do_not_grant_consent(self):
        for i, text in enumerate(("记住：配色=松绿，不保存到长期记忆","记住：标题=蓝色，不写入长期记忆",
                                  "记住：使用紫色，不记录","记住：样式=左对齐，不存入工作区")):
            self.assertNotIn("preference_saved", self.event(str(i),text))
        self.assertFalse(common.scan_memories_dir(self.store))
        self.event("source","检查目录索引")
        self.write(self.ledger,"目录索引，专用校验词 INDEX_ZETA")
        self.event("source","继续",["检查目录索引","继续"])
        for i,t in enumerate(("请润色这句话：继续上次的目录索引","请改写：继续上次的目录索引",
                              "翻译为英文：继续上次的目录索引", "比如，继续上次的目录索引",
                              "Please paraphrase: resume the previous chat about INDEX_ZETA")):
            self.assertNotIn("INDEX_ZETA",self.event("edit"+str(i),t),t)

    def test_stop_does_not_restore_invalidated_auto_saved_card_or_request_review(self):
        for i, status in enumerate(("status: archived", "expires: 2000-01-01","summary: 保密内容")):
            self.event("auto"+str(i),f"确认进度：模块{i}=已检查图标｜下一步统一线宽")
            card=next(Path(c["path"]) for c in common.scan_memories_dir(self.store) if c["title"] == f"模块{i}")
            self.write(card, "---\ntype: project\n"+status+"\n---\nverify")
            before = card.read_bytes()
            self.assertEqual(self.state()["saved_preference_turn"], 1)
            self.assertEqual(self.stop(), {})
            self.assertEqual(self.stop(), {})
            self.assertEqual(card.read_bytes(), before)
            self.assertFalse(common.scan_memories_dir(self.store))
            self.assertNotIn("保密内容",json.dumps(self.state(),ensure_ascii=False))

    def test_budget_preserves_explicit_correction_before_later_topic(self):
        common.atomic_write_json(self.data / "config.json", {"max_injection_chars":1200})
        self.event("init","以后用简体中文回复，回答简洁，先给结论再展开。")
        self.event("progress","确认进度：联调=已检查索引｜下一步核对标题")
        out=self.event("new","继续核对表格", ["草案" * 1000,"更正，按青灰色定稿","检查表格" * 500,"继续核对表格"],cp=True)
        for value in ("青灰色","简体中文","联调"):
            self.assertIn(value, out)
        self.assertLessEqual(len(out),1200)
    def test_stale_row_cannot_replay_a_preference_revoked_by_a_different_conversation(self):
        for i, (live, invocation) in enumerate([("",1),("",2),("记住：配色=海蓝",1)]):
            with self.subTest(invocation=invocation,live=bool(live)):
                old="记住：配色=海蓝"
                cid="origin"+str(i)
                self.event(cid,old,steps=1)
                self.event(cid,"继续工作", [old,"继续工作"], steps=2)
                self.assertIn("memory_revoked", self.event("other"+str(i),"忘记：配色"))
                self.assertEqual(common.scan_memories_dir(self.store),[])
                out=self.event(cid,live,[old],invocation=invocation,steps=1)
                self.assertNotIn("preference_saved",out)
                self.assertEqual(self.state()["fallback_turns"],2)
                self.assertNotIn("海蓝",self.event("fresh"+str(i),"配色是什么"))
                self.assertFalse(common.scan_memories_dir(self.store))
    def test_cold_start_at_delayed_fourth_request(self):
        h=["比较选项","核对方向","采用第二项"]
        a,b="记住：配色=松绿","记住：字体=等线"
        for cid, first in (("steps",4),("missingsteps",0)):
            events=[(h,a,first,0),(h+[a],b,5 if first else 0,0),(h+[a,b],b,5 if first else 0,1)]
            observed=[]
            for rows,text,steps,inv in events:
                msg=self.event(cid,text,rows,steps=steps,invocation=inv)
                observed.append((self.state()["fallback_turns"],self.state()["pending_turns"],"preference_saved" in msg))
            self.assertEqual(observed,[(4,1,True),(5,1,True),(5,0,False)])

    def test_stale_recovery_while_live_input_is_still_an_old_turn(self):
        h=["一","二","三","记住：配色=松绿","记住：字体=等线"]
        for i,text in enumerate(h,1):
            self.event("writer",text,h[:i],steps=i)
        self.assertIn("memory_revoked",self.event("other","忘记：配色"))
        for index,live,inv in ((4,4,1),(5,4,1),(5,4,0),(5,5,1)):
            msg=self.event("writer",h[live-1],h[:index],steps=5,invocation=inv)
            self.assertNotIn("preference_saved",msg)
            self.assertEqual((self.state()["fallback_turns"],self.state()["pending_turns"]),(5,0))
        self.assertNotIn("松绿",self.event("fresh","配色是什么"))

    def test_editorial_request_never_promotes_an_empty_transcript_to_a_fork(self):
        self.event("one","核对目录")
        self.write(self.ledger,"目录索引 PRIVATE_PARENT")
        self.event("one","继续",["核对目录","继续"],steps=2)
        msg=self.event("cold","请润色这句话：继续上次的目录索引",[],steps=3)
        self.assertNotIn("inherited",msg)
        self.assertNotIn("PRIVATE_PARENT",msg)
        self.assertFalse(self.ledger.exists())  # partial transcript, no writes yet
        request="请润色这句话：继续上次的目录索引"
        confirmed=self.event("cold",request,["核对","新主题",request],steps=3,invocation=1)
        self.assertNotIn("inherited",confirmed)
        self.assertNotIn("PRIVATE_PARENT",confirmed)
        self.assertFalse(self.ledger.exists(), "editing a phrase does not start a ledger")

    def test_stop_skips_delivery_while_the_transcript_still_shows_a_prior_opt_out(self):
        h=["此轮只读检查，不保存到长期记忆"]
        self.event("writer",h[0],h,steps=1)
        self.event("writer","确认进度：颜色=已核对色号｜下一步试印",h,steps=2)
        card=next(self.store.glob("progress-*.md"))
        self.write(card,"---\nstatus: archived\n---\nno longer available")
        self.payload["lastUserInput"]=""
        self.assertTrue(self.state()["pending_turns"])
        with patch.object(stop_hook.continuity, "record_delivery") as record:
            self.assertEqual(self.stop(), {})
            record.assert_not_called()

    def test_named_preference_does_not_capture_an_appended_task(self):
        for i,text in enumerate(("记住：默认用英文回复并且用中文回复","记住：默认用中文回复并且回答简洁并且顺便帮我发消息",
                                 "记住：配色=墨绿，顺便帮我整理索引","记住：颜色=白色，帮我写个脚本",
                                 "Remember: style=short, then send a message", "记住：配色=青色。接下来做个演示")):
            self.assertNotIn("preference_saved",self.event(str(i),text))
        self.assertFalse(common.scan_memories_dir(self.store))
        self.assertIn("preference_saved",self.event("color","记住：配色=深青底，银白字，编号雪雀73"))
    def test_five_requests_all_causal_arrival_orders(self):
        """720 transcript length paths, with unique, identical and alternating utterances."""
        import itertools
        rows = list(itertools.product(*(range(i+1) for i in range(1,6))))
        self.assertEqual(len(rows),720)
        for words in (["a","b","c","d","e"], ["a"]*5, ["a","b","a","b","a"]):
            for order in rows:
                state = {}
                peak = 0
                def invoke(turn, count, text, invocation):
                    nonlocal peak
                    peak=max(peak,count)
                    info={"requests":list(enumerate(words[:count])), "user_turns":count,
                          "recent_user_inputs":words[:count][-3:], "ends_with_user_request":bool(count),
                          "first_step_index":0 if count else None, "max_step_index":count-1}
                    event={"lastUserInput":text,"initialNumSteps":turn,"invocationNum":invocation}
                    value=common.logical_turn(state,info,event,pre=True)
                    self.assertEqual((value,state["pending_turns"]),(turn,turn-peak),(order,words,turn,count,invocation))
                    return info["fresh_input"]
                for step, count in enumerate(order,1):
                    self.assertTrue(invoke(step,count,words[step-1],0))
                    self.assertFalse(invoke(step,count,words[step-1],0))
                    self.assertFalse(invoke(step,count,"",1))
                self.assertFalse(invoke(5,5,words[4],1))
                self.assertFalse(invoke(5,4,"",1))
                self.assertFalse(invoke(5,5,words[3],1))
    def test_repeated_callback_without_text_cannot_reenable_writes(self):
        history=["先查目录"]
        optout="记住：配色=松绿，不保存到长期记忆"
        for cid, cold in (("cold-opt",True), ("normal-opt",False)):
            if not cold:
                self.event(cid,history[0],history,steps=1)
            self.event(cid,optout,history,steps=2)
            self.event(cid,"",history,steps=2,invocation=1)
            self.assertTrue(self.state()["memory_read_only"])
            for file in (self.ledger,self.store/"card.md"):
                call = {"name":"write_file","args":{"Path":str(file),"Content":"test"}}
                self.assertEqual(post.guard_memory_write(dict(self.payload,toolCall=call))["decision"],"deny")
            if cold:
                self.assertFalse(self.ledger.exists())
            self.assertFalse(common.scan_memories_dir(self.store))
            self.event(cid,"核对索引",history+[optout,"核对索引"],steps=3)
            self.assertFalse(self.state()["memory_read_only"])

    def test_compound_style_prefix_cannot_be_reclassified_as_an_unstructured_rule(self):
        for bad in ("记住：默认用英文回复并且用中文回复","记住：默认用中文回复并且回答简洁并且顺便帮我发消息",
                    "记住：默认用英文回答，替我写工作总结","Remember: Always answer in English and send a report"):
            self.assertFalse(recall.memory_requests(bad), bad)
        self.assertIn("preference_saved",self.event("compound","记住：默认用英文回复并且回答简洁"))
        self.assertEqual({c["title"] for c in common.scan_memories_dir(self.store)}, {"回复语言","回复篇幅"})
    def test_replay_at_current_step_cannot_replace_a_pending_opt_out(self):
        h=["一","二","三","记住：配色=松绿","记住：字体=等线，不保存到长期记忆"]
        for i in range(1,5):
            self.event("current",h[i-1],h[:i],steps=i)
        self.event("current",h[-1],h[:4],steps=5)
        self.event("withdraw","忘记：配色")
        for count, prompt, invocation in [(3,"",1),(4,h[3],0),(5,"",1),(5,h[3],0),(5,h[3],1)]:
            self.event("current",prompt,h[:count],steps=5,invocation=invocation)
            self.assertEqual(self.state()["fallback_turns"],5)
            self.assertEqual(self.state()["pending_turns"],int(count<5))
            self.assertTrue(self.state()["memory_read_only"])
            self.assertFalse(common.scan_memories_dir(self.store))
            call={"name":"write_file","args":{"Path":str(self.ledger),"Content":"should not persist"}}
            self.assertEqual(post.guard_memory_write(dict(self.payload,toolCall=call))["decision"],"deny")

    def test_cold_start_known_step_gap_even_with_same_text(self):
        h=["一","二","继续"]
        self.event("cold","继续",h,steps=4)
        self.assertEqual((self.state()["fallback_turns"],self.state()["pending_turns"]),(4,1))
        self.event("cold","核对",h,steps=5)
        self.assertEqual((self.state()["fallback_turns"],self.state()["pending_turns"]),(5,2))
        self.event("cold","核对",h+["继续","核对"],steps=5,invocation=1)
        self.assertEqual((self.state()["fallback_turns"],self.state()["pending_turns"]),(5,0))

    def test_cold_catchup_cannot_revive_a_revoked_rule(self):
        command="记住：配色=松绿"
        history=["核对", command]
        for n, windows in enumerate(((2,), (1,2), (1,0,2,1,2))):
            cid=f"revoked-{n}"
            # Step 0 is present, so only this one live request is missing.
            self.assertIn("preference_saved", self.event(cid,command,history[:1],steps=2))
            self.event(cid,"",[],steps=2,invocation=1)
            self.assertIn("memory_revoked",self.event(f"revoke-{n}","忘记：配色"))
            for count in windows:
                for prompt, inv in (("",1),(command,0),("",2)):
                    msg=self.event(cid,prompt,history[:count],steps=2,invocation=inv)
                    self.assertNotIn("preference_saved",msg)
                    self.assertFalse(common.scan_memories_dir(self.store))
                    self.assertEqual(self.state()["saved_preference_turn"],self.state()["fallback_turns"])
            self.assertEqual(self.state()["pending_turns"],0)

    def test_delayed_prefix_never_unlocks_opt_out(self):
        old="记住：配色=松绿"
        request="记住：字体=等线，不保存到长期记忆"
        history=["核对",old,request]
        for n, windows in enumerate(((2,3), (1,2,3), (3,2,3), (2,1,0,3))):
            cid=f"late-{n}"
            self.event(cid,request,[],steps=3)
            for count in windows:
                for prompt,inv in (("",1),(old,0),("",0),(old,1)):
                    self.event(cid,prompt,history[:count],steps=3,invocation=inv)
                    self.assertTrue(self.state()["memory_read_only"])
                    self.assertFalse(common.scan_memories_dir(self.store))
                    self.assertFalse(self.ledger.exists())
                    call={"name":"write_file","args":{"Path":str(self.ledger),"Content":"not allowed"}}
                    self.assertEqual(post.guard_memory_write(dict(self.payload,toolCall=call))["decision"],"deny")
                    self.assertEqual(self.stop(),{})
            self.assertEqual(self.state()["pending_turns"],0)
            self.event(cid,"下一轮",history+["下一轮"],steps=4)
            self.assertFalse(self.state()["memory_read_only"])

    def test_stop_ignores_a_prior_request_replayed_by_the_host(self):
        for i,old in enumerate(("此轮只读检查，不保存到长期记忆","仅回复 OK")):
            cid=f"late-stop-{i}"
            self.event(cid,old,steps=1)
            request=f"确认进度：颜色{i}=已核对色号｜下一步试印"
            self.event(cid,request,[old],steps=2)
            card=next(Path(c["path"]) for c in common.scan_memories_dir(self.store)
                      if c["title"]==f"颜色{i}")
            self.write(card,"---\nstatus: archived\n---\nclosed")
            self.payload["lastUserInput"]=old
            self.assertEqual(self.stop(), {})
            self.assertFalse(self.state()["memory_read_only"])
            self.assertFalse(common.scan_memories_dir(self.store))

    def test_transcript_only_partial_prefix_cannot_issue_a_stale_command(self):
        history=["核对","记住：配色=松绿","记住：标题=蓝色，不写入长期记忆"]
        for count in (1,2,3):
            self.event("partial","",history[:count],steps=3,invocation=1)
            self.assertFalse(common.scan_memories_dir(self.store))
            self.assertTrue(self.state()["memory_read_only"])
            self.assertFalse(self.ledger.exists())
        self.event("partial","",history+["新任务"],steps=4,invocation=1)
        self.assertFalse(self.state()["memory_read_only"])

    def test_backfill_counts_only_users_and_keeps_current_receipts(self):
        import itertools
        # Step 0 and step 4 are history. Step 11 and 17 are live requests.
        # The other steps (tool calls, answers) must not become user turns.
        for words in (["one","two","three","four"], ["same"]*4):
            for before,during,after in itertools.product(range(3), range(4), range(5)):
                state={}
                history=list(zip([0,4,11,17],words))
                peak=before
                def call(count,step,live,inv):
                    rows=history[:count]
                    info=dict(requests=rows, user_turns=count, recent_user_inputs=[x[1] for x in rows[-3:]],
                              ends_with_user_request=bool(rows), first_step_index=0 if rows else None,
                              max_step_index=rows[-1][0] if rows else -1)
                    event=dict(lastUserInput=live,initialNumSteps=step,invocationNum=inv)
                    turn=common.logical_turn(state,info,event,pre=True)
                    return turn,state["pending_turns"],info["fresh_input"]
                self.assertEqual(call(before,12,words[2],0),(before+1,1,True))
                state["saved_preference_turn"]=before+1
                peak=max(peak,during)
                self.assertEqual(call(during,18,words[3],0),
                                 (min(peak,2)+2,4-max(peak,2),True))
                state["suppress_stop_turn"]=min(peak,2)+2
                for count in (after,0,4,3,4):
                    peak=max(peak,count)
                    self.assertEqual(call(count,18,"",1),(min(peak,2)+2,4-max(peak,2),False))
                    self.assertEqual(state["saved_preference_turn"],min(peak,2)+1)
                    self.assertEqual(state["suppress_stop_turn"],min(peak,2)+2)

    def test_blank_opening_then_historical_replays_never_release_writes(self):
        command="记住：配色=松绿"
        optout="记住：字体=等线，不保存到长期记忆"
        self.event("source",command)
        self.event("other","忘记：配色")
        history=["核对",command,optout]
        for n, first in enumerate((0,1,2)):
            for finish in ("",command,optout):
                cid=f"blank-{n}-{len(finish)}"
                self.event(cid,"",history[:first],steps=12,indices=[0,4,11])
                for count,live,inv in ((2,command,0),(1,"",1),(2,command,1),(3,finish,1),(3,command,0)):
                    self.event(cid,live,history[:count],steps=12,invocation=inv,indices=[0,4,11])
                    self.assertTrue(self.state()["memory_read_only"])
                    self.assertFalse(common.scan_memories_dir(self.store))
                    self.assertFalse(self.ledger.exists())
                    call={"name":"write_file","args":{"Path":str(self.ledger),"Content":"denied"}}
                    self.assertEqual(post.guard_memory_write(dict(self.payload,toolCall=call))["decision"],"deny")
                self.assertEqual((self.state()["fallback_turns"],self.state()["pending_turns"]),(3,0))
                self.event(cid,"核对设置",history+["核对设置"],steps=17,indices=[0,4,11,16])
                self.assertFalse(self.state()["memory_read_only"])

    def test_live_progress_after_empty_prefix_tracks_its_own_turn(self):
        for i, first in enumerate((0,1,2)):
            subject=f"样式{i}"
            command=f"确认进度：{subject}=已核对色号｜下一步试印"
            history=["核对","比较",command]
            cid=f"progress-{i}"
            self.event(cid,"",history[:first],steps=12,indices=[0,4,11])
            out=self.event(cid,command,history[:first],steps=12,indices=[0,4,11])
            # A blank preceding the live sentence leaves its source ambiguous.
            self.assertNotIn("progress_saved",out)
            self.assertTrue(self.state()["memory_read_only"])
            confirmed=self.event(cid,"",history,steps=12,invocation=1,indices=[0,4,11])
            self.assertIn("progress_saved",confirmed)
            card=next(Path(c["path"]) for c in common.scan_memories_dir(self.store) if c["title"]==subject)
            self.write(card,"---\nstatus: archived\n---\nclosed")
            self.event(cid,"",history,steps=12,invocation=1,indices=[0,4,11])
            self.assertEqual(self.state()["fallback_turns"],3)
            self.assertEqual(self.state()["saved_preference_turn"],3)
            self.assertEqual(self.stop(), {})
            self.assertIn("status: archived", card.read_text("utf8"))

    def test_stale_opening_cannot_override_a_proven_current_opt_out(self):
        old="记住：配色=松绿"
        now="记住：字体=等线，不保存到长期记忆"
        rows=["核对",old,now]
        # Old text in the callback conflicts with the actual user row. Cases
        # include a rollback and a current row delivered without any prior wait.
        for i,counts in enumerate(((3,), (2,1,3), (2,0,3))):
            cid=f"old-open-{i}"
            if i:
                self.event(cid,"",rows[:2],steps=12,indices=[0,4,11])
            for count in counts:
                self.event(cid,old,rows[:count],steps=12,indices=[0,4,11])
                self.assertFalse(common.scan_memories_dir(self.store))
                self.assertTrue(self.state()["memory_read_only"])

    def test_unseen_current_request_survives_rollback_after_blank_callback(self):
        import itertools
        for steps in ((0,1,2,3),(0,4,11,17)):
            for head,first,second in itertools.product((1,2),range(3),range(4)):
                state={}
                texts=["A","B","C","D"]
                before=0
                def call(n,amount,text,inv=0):
                    nonlocal before
                    before=max(before,amount)
                    info={"requests":list(zip(steps,texts))[:amount], "user_turns":amount,
                          "recent_user_inputs":texts[:amount][-3:], "ends_with_user_request":bool(amount),
                          "first_step_index":0 if amount else None, "max_step_index":steps[amount-1] if amount else -1}
                    number=common.logical_turn(state,info,dict(lastUserInput=text,initialNumSteps=steps[n-1]+1,
                                                              invocationNum=inv),pre=True)
                    return number,state["pending_turns"],info["fresh_input"]
                self.assertEqual(call(3,head,""),(head,0,False))
                # Replays of an actually seen row do not count as new instructions,
                # even if the row has temporarily disappeared from the transcript.
                self.assertEqual(call(3,first,texts[head-1]),(before,0,False))
                self.assertEqual(call(3,first,"C"),(before+1,1,True))
                state["saved_preference_turn"]=before+1
                self.assertEqual(call(4,second,"D"),(min(before,2)+2,4-max(2,before),True))
                state["suppress_stop_turn"]=min(before,2)+2
                for n in (3,4,1,4):
                    self.assertEqual(call(4,n,"",1),(4,4-before,False))
                    self.assertEqual((state["saved_preference_turn"],state["suppress_stop_turn"]),(3,4))
                self.assertNotIn("awaiting_step",state)
                self.assertNotIn("C",state["request_fingerprints"])

    def test_rollback_after_blank_keeps_real_milestone_receipt(self):
        rows=["核对","比较","确认进度：样式=已核对色号｜下一步试印"]
        self.event("back","",rows[:2],steps=12,indices=[0,4,11])
        msg=self.event("back",rows[2],rows[:1],steps=12,indices=[0,4,11])
        self.assertNotIn("progress_saved",msg)
        self.assertTrue(self.state()["memory_read_only"])
        self.assertEqual((self.state()["fallback_turns"],self.state()["pending_turns"]),(3,1))
        self.assertIn("progress_saved",self.event("back","",rows,steps=12,invocation=1,indices=[0,4,11]))
        card=next(self.store.glob("progress-*.md"))
        self.write(card,"---\nstatus: archived\n---\nclosed")
        self.event("back","",rows,steps=12,invocation=1,indices=[0,4,11])
        self.assertEqual(self.state()["saved_preference_turn"],3)
        self.assertEqual(self.stop(), {})
        self.assertIn("status: archived", card.read_text("utf8"))

    def test_known_directive_missing_from_rolled_back_file_is_never_new_intent(self):
        marker="记住：配色=松绿"
        optout="记住：字体=等线，不保存到长期记忆"
        for n,(head,blank,answer) in enumerate((n,b,a) for n in (0,1,2) for b in (True,False)
                                               for a in ("deny","progress","reaffirm")):
            current={"deny":optout, "progress":f"确认进度：边框{n}=已核对｜下一步试印", "reaffirm":marker}[answer]
            history=["核对",marker,current]
            cid=f"prior-{n}"
            self.event(cid,"核对",steps=1)
            self.event(cid,marker,history[:2],steps=5,indices=[0,4])
            self.event(f"withdraw-{n}","忘记：配色")
            if blank:
                self.event(cid,"",history[:head],steps=12,indices=[0,4])
            for count in (head,0,1,2):
                self.event(cid,marker,history[:count],steps=12,indices=[0,4])
                self.assertTrue(self.state()["memory_read_only"])
                self.assertNotIn("配色",[c["title"] for c in common.scan_memories_dir(self.store)])
            msg=self.event(cid,current,history,steps=12,invocation=1,indices=[0,4,11])
            self.assertEqual(self.state()["fallback_turns"],3)
            self.assertEqual(self.state()["memory_read_only"],answer=="deny")
            self.assertEqual("progress_saved" in msg,answer=="progress")
            self.assertEqual("preference_saved" in msg,answer=="reaffirm")
            self.assertNotIn(marker,json.dumps(self.state(),ensure_ascii=False))
            if answer=="progress":
                card=next(Path(c["path"]) for c in common.scan_memories_dir(self.store) if c["title"]==f"边框{n}")
                self.write(card,"---\nstatus: archived\n---\nclosed")
                self.assertEqual(self.stop(), {})
                self.assertIn("status: archived", card.read_text("utf8"))
            if answer=="deny":
                call={"name":"write_file","args":{"Path":str(self.ledger),"Content":"denied"}}
                self.assertEqual(post.guard_memory_write(dict(self.payload,toolCall=call))["decision"],"deny")

    def test_unseen_history_does_not_reactivate_an_older_preference(self):
        command="记住：配色=松绿"
        for n,head in enumerate((0,1)):
            cid=f"unseen-{n}"
            self.event("prior-"+cid,command)
            self.event("remove-"+cid,"忘记：配色")
            rows=["核对",command,"不保存到长期记忆"]
            msg=self.event(cid,command,rows[:head],steps=12,indices=[0,4,11])
            self.assertNotIn("preference_saved",msg)
            self.assertTrue(self.state()["memory_read_only"])
            self.event(cid,"",rows,steps=12,invocation=1,indices=[0,4,11])
            self.assertTrue(self.state()["memory_read_only"])
            self.assertFalse(common.scan_memories_dir(self.store))

    def test_cold_history_cannot_overwrite_a_newer_card_decision(self):
        command="记住：配色=松绿"
        for n,(other,expected) in enumerate((("忘记：配色",[]),("记住：配色=冰蓝",["冰蓝"]))):
            cid=f"newer-{n}"
            self.event("seed-"+cid,command)
            self.event(cid,command,[],steps=2)
            self.event("change-"+cid,other)
            out=self.event(cid,"",["核对",command],steps=2,invocation=1)
            self.assertNotIn("preference_saved",out)
            self.assertEqual([c["summary"] for c in common.scan_memories_dir(self.store)],expected)
            # A newly confirmed instruction is a deliberate update.
            msg=self.event(cid,command,["核对",command,command],steps=3)
            self.assertIn("preference_saved",msg)
            self.assertEqual([c["summary"] for c in common.scan_memories_dir(self.store)],["松绿"])

    def test_provisional_repeats_count_once_but_cannot_authorize_a_write(self):
        # An old phrase can be a normal message, an opt-out or a directive.
        # Only the real current user step can settle which request it is.
        for i,old in enumerate(("比较","此轮只读检查，不保存到长期记忆","记住：配色=松绿")):
            for j,actual in enumerate(("记住：字体=等线，不保存到长期记忆",
                                      f"确认进度：区块{i}=已检查｜下一步试印",f"记住：主题{i}=青色")):
                cid=f"overlap-{i}-{j}"
                self.event(cid,"核对",steps=1)
                self.event(cid,old,["核对",old],steps=5,indices=[0,4])
                if i==2:
                    self.event(f"withdraw-{j}","忘记：配色")
                self.event(cid,old,["核对"],steps=12,indices=[0])
                self.assertTrue(self.state()["memory_read_only"])
                self.assertEqual((self.state()["fallback_turns"],self.state()["pending_turns"]),(3,1))
                rows=["核对",old,actual]
                msg=self.event(cid,actual,rows,steps=12,invocation=1,indices=[0,4,11])
                self.assertEqual("progress_saved" in msg,j==1)
                self.assertEqual("preference_saved" in msg,j==2)
                self.assertEqual(self.state()["memory_read_only"],j==0)
                self.assertNotIn("配色",[c["title"] for c in common.scan_memories_dir(self.store)])
                self.event(cid,"",rows,steps=12,invocation=2,indices=[0,4,11])
                self.assertEqual(self.state()["memory_read_only"],j==0)
                self.assertEqual((self.state()["fallback_turns"],self.state()["pending_turns"]),(3,0))
                if j==0:
                    call={"name":"write_file","args":{"Path":str(self.ledger),"Content":"deny"}}
                    self.assertEqual(post.guard_memory_write(dict(self.payload,toolCall=call))["decision"],"deny")

    def test_confirmed_user_step_survives_trailing_model_and_tool_rows(self):
        # initialNumSteps can grow between callbacks. A check result after
        # the current USER_INPUT cannot turn that input into a stale row.
        for prefix in ("","比较"):
            for n,actual in enumerate(("记住：字体=等线，不保存到长期记忆","确认进度：排版=已统一｜下一步校样")):
                cid=f"tail-{len(prefix)}-{n}"
                self.event(cid,"核对",steps=1)
                self.event(cid,"比较",["核对","比较"],steps=5,indices=[0,4])
                self.event(cid,prefix,["核对"],steps=12,indices=[0])
                msg=self.event(cid,"",["核对","比较",actual],steps=13,invocation=1,indices=[0,4,11],cp=True)
                self.assertEqual(self.state()["fallback_turns"],3)
                self.assertEqual(self.state()["memory_read_only"],n==0)
                self.assertEqual("progress_saved" in msg,n==1)
                self.assertNotIn("progress_saved", self.event(cid,actual,["核对","比较",actual],steps=13,
                                                           invocation=2,indices=[0,4,11],cp=True))

    def test_old_missing_slot_cannot_consume_a_new_request_or_its_receipts(self):
        for i,steps in enumerate(([0,1,2,3,4], [0,4,11,17,23])):
            for j,kind in enumerate(("milestone","optout","revoked")):
                cid=f"slots-{i}-{j}"
                previous="记住：配色=松绿" if kind=="revoked" else "比较版本"
                final=(f"确认进度：样式{i}=已核对色号｜下一步试印" if kind=="milestone"
                       else "记住：字体=等线，不保存到长期记忆")
                rows=["核对","比较","核对版式",previous,final]
                def emit(n,live,count,inv=0):
                    return self.event(cid,live,rows[:count],steps=steps[n-1]+1,invocation=inv,indices=steps)
                for n in range(1,4):
                    emit(n,rows[n-1],n)
                emit(4,"",3)
                emit(4,rows[1],1)
                if kind=="milestone":
                    # Two undocumented inputs cannot be disambiguated before
                    # the log arrives. Reserve both slots and fail closed.
                    self.assertNotIn("progress_saved",emit(5,final,3))
                    self.assertEqual((self.state()["fallback_turns"],self.state()["pending_turns"]),(5,2))
                    self.assertTrue(self.state()["memory_read_only"])
                    self.assertIn("progress_saved",emit(5,"",5,1))
                    self.assertEqual(self.state()["saved_preference_turn"],5)
                    card=next(Path(c["path"]) for c in common.scan_memories_dir(self.store) if c["title"]==f"样式{i}")
                    self.write(card,"---\nstatus: archived\n---\nclosed")
                else:
                    if kind=="revoked":
                        self.event(f"mark-{i}",previous)
                        self.event(f"withdraw-{i}","忘记：配色")
                    emit(5,rows[1],4)
                    emit(5,"",4,1)
                    self.assertTrue(self.state()["memory_read_only"])
                    self.assertFalse(common.scan_memories_dir(self.store))
                emit(5,"",5,2)
                self.assertEqual((self.state()["fallback_turns"],self.state()["pending_turns"]),(5,0))
                if kind=="milestone":
                    self.assertEqual(self.stop(), {})
                    self.assertIn("status: archived", card.read_text("utf8"))
                else:
                    self.assertTrue(self.state()["memory_read_only"])
                    call={"name":"write_file","args":{"Path":str(self.ledger),"Content":"denied"}}
                    self.assertEqual(post.guard_memory_write(dict(self.payload,toolCall=call))["decision"],"deny")
                    self.assertFalse(common.scan_memories_dir(self.store))

    def test_authoritative_request_after_rollback_wins_even_before_checkpoint(self):
        old="记住：配色=松绿"
        now="不保存到长期记忆"
        for n,steps in enumerate(([0,1,2],[0,4,11])):
            cid=f"checkpoint-{n}"
            self.event(cid,"核对",steps=1)
            self.event(cid,old,["核对",old],steps=steps[1]+1,indices=steps)
            self.event(f"withdraw-{n}","忘记：配色")
            self.event(cid,"",["核对"],steps=steps[1]+1,invocation=1,indices=steps)
            self.event(cid,old,["核对",old,now],steps=steps[2]+1,indices=steps,cp=True)
            self.assertTrue(self.state()["memory_read_only"])
            self.assertFalse(common.scan_memories_dir(self.store))

    def test_two_missing_steps_with_every_prefix_length_and_old_input(self):
        # Independent oracle: visible prefixes may shrink, but only step 5
        # may authorize step 5's request. Old steps cannot fire on catch-up.
        import itertools
        for ids in ([0,1,2,3,4],[0,4,11,17,23]):
            rows=list(zip(ids,["first","compare","layout","revoked","current"]))
            for a,b,c,d,mode in itertools.product(range(4),range(4),range(6),range(6),
                                                  ("compare","","current")):
                state={}
                def call(number,count,text,inv=0):
                    given=rows[:count]
                    info=dict(requests=given, user_turns=count, recent_user_inputs=[r[1] for r in given[-3:]],
                              ends_with_user_request=bool(given),first_step_index=0 if given else None,
                              max_step_index=given[-1][0] if given else -1)
                    value=common.logical_turn(state,info,dict(lastUserInput=text,invocationNum=inv,
                                               initialNumSteps=ids[number-1]+1),pre=True)
                    if info["input_ready"]:
                        return value,info["confirmed_prompt"]
                    return value,None
                self.assertEqual(call(3,3,"layout"),(3,"layout"))
                self.assertIsNone(call(4,a,"")[1])
                self.assertIsNone(call(4,b,"compare")[1])
                events=[call(5,c,mode),call(5,d,"",1),call(5,5,"",2),call(5,5,"compare",0)]
                self.assertEqual([r for _,r in events if r],["current"],(a,b,c,d,mode))
                self.assertEqual((state["fallback_turns"],state["pending_turns"]),(5,0))
                self.assertEqual(state["live_prompt_hash"],common.sha256_text("current"))

    def test_unresolved_gap_then_unseen_old_sentence_never_releases_permission(self):
        old="记住：配色=松绿"
        for n,indices in enumerate(([0,1,2,3,4],[0,4,11,17,23])):
            for k,actual in enumerate(("记住：字体=等线，不保存到长期记忆", f"确认进度：样式{n}=已核对｜下一步试印")):
                cid=f"double-gap-{n}-{k}"
                history=["核对","比较","排版",old,actual]
                for i in range(3):
                    self.event(cid,history[i],history[:i+1],steps=indices[i]+1,indices=indices)
                self.event(cid,"",history[:3],steps=indices[3]+1,indices=indices)
                self.event(f"source-{cid}",old)
                self.event(f"other-{cid}","忘记：配色")
                self.event(cid,old,history[:3],steps=indices[4]+1,indices=indices)
                self.assertTrue(self.state()["memory_read_only"])
                self.assertNotIn("配色",[c["title"] for c in common.scan_memories_dir(self.store)])
                msg=self.event(cid,"",history,steps=indices[4]+1,indices=indices,invocation=2,cp=True)
                self.assertEqual("progress_saved" in msg,k==1)
                self.assertEqual(self.state()["memory_read_only"],k==0)
                self.assertNotIn("配色",[c["title"] for c in common.scan_memories_dir(self.store)])
                if k:
                    self.assertEqual(self.state()["saved_preference_turn"],5)

    def test_current_explicit_step_first_seen_on_a_later_callback(self):
        for n,(inv,live) in enumerate(((0,""),(1,""),(1,"比较"),(1,"当轮输入"))):
            cid=f"late-current-{n}"
            self.event(cid,"核对",steps=1)
            self.event(cid,"比较",["核对","比较"],steps=5,indices=[0,4])
            current=f"确认进度：模块{n}=已检查｜下一步复测"
            rows=["核对","比较",current]
            text=current if live=="当轮输入" else live
            message=self.event(cid,text,rows,steps=12,invocation=inv,indices=[0,4,11],cp=True)
            self.assertIn("progress_saved",message)
            self.assertEqual(self.state()["saved_preference_turn"],3)
            self.event(cid,"比较",rows+["不保存到长期记忆"],steps=18,invocation=1,indices=[0,4,11,17],cp=True)
            self.event(cid,"",rows+["不保存到长期记忆"],steps=18,invocation=2,indices=[0,4,11,17])
            self.assertTrue(self.state()["memory_read_only"])

    def test_first_seen_invocation_with_incomplete_tail_never_commits_a_predecessor(self):
        previous="记住：配色=松绿"
        for case,(when,checkpoint,live) in enumerate((a,b,c) for a in (4,5) for b in (False,True)
                                                    for c in ("",previous,"now")):
            for kind in ("progress","deny"):
                cid=f"advance-{case}-{kind}"
                actual=(f"确认进度：模块{case}=已核实｜下一步校样" if kind=="progress"
                        else "记住：字体=等线，不保存到长期记忆")
                ids=[0,4,11,17,23]
                rows=["核对","比较","排版",previous,actual]
                def event(count,text,step,inv,cp=False):
                    return self.event(cid,text,rows[:count],steps=step,invocation=inv,indices=ids,cp=cp)
                event(3,rows[2],12,0)
                event(3,"",18,0)
                self.event("mark-"+cid,previous)
                self.event("withdraw-"+cid,"忘记：配色")
                emitted=[]
                for count,text,inv,tail in ((when,actual if live=="now" else live,1,False),
                                            (4,"",2,False),(5,"",3,checkpoint),(5,previous,4,checkpoint)):
                    emitted.append(event(count,text,25 if checkpoint else 24,inv,tail))
                    self.assertNotIn("配色",[c["title"] for c in common.scan_memories_dir(self.store)])
                    if kind=="deny":
                        self.assertTrue(self.state()["memory_read_only"])
                        call={"name":"write_file","args":{"Path":str(self.ledger),"Content":"denied"}}
                        self.assertEqual(post.guard_memory_write(dict(self.payload,toolCall=call))["decision"],"deny")
                self.assertEqual(sum("progress_saved" in msg for msg in emitted),int(kind=="progress"))
                self.assertEqual((self.state()["fallback_turns"],self.state()["pending_turns"]),(5,0))
                if kind=="progress":
                    self.assertEqual(self.state()["saved_preference_turn"],5)

    def test_temporary_tail_hold_restores_only_the_current_confirmed_policy(self):
        for i,(trailing,blocked) in enumerate((step,b) for step in (4,5) for b in (True,False)):
            cid=f"temporary-{i}"
            indices=[0,4,11,17,23]
            actual="此轮只读检查" if blocked else f"确认进度：模块{i}=已核实｜下一步校样"
            rows=["核对","比较","排版","检查",actual]
            self.event(cid,rows[3],rows[:4],steps=18,indices=indices)
            self.event(cid,actual,rows,steps=24,indices=indices)
            if not blocked:
                card=next(Path(c["path"]) for c in common.scan_memories_dir(self.store) if c["title"]==f"模块{i}")
                self.write(card,"---\nstatus: archived\n---\nclosed")
            for count in (5,trailing,5):
                self.event(cid,"检查",rows[:count],steps=25,invocation=1,indices=indices)
                self.assertTrue(self.state()["memory_read_only"])
            self.event(cid,actual,rows,steps=25,invocation=2,indices=indices,cp=True)
            self.assertEqual(self.state()["memory_read_only"],blocked)
            self.assertEqual(self.stop(), {})
            self.assertEqual(self.state()["memory_read_only"], blocked)

    def test_stale_readonly_sentence_cannot_override_the_confirmed_current_row(self):
        for i,blocked in enumerate((True,False)):
            previous="先检查排版" if blocked else "本轮只读检查，不保存到长期记忆"
            current="不保存到长期记忆" if blocked else "确认进度：版面=已核实｜下一步试印"
            rows=["核对","比较","排版",previous,current]
            ids=[0,4,11,17,23]
            cid=f"policy-{i}"
            self.event(cid,previous,rows[:4],steps=18,indices=ids)
            self.event(cid,current,rows,steps=24,indices=ids)
            if not blocked:
                card=next(self.store.glob("progress-*.md"))
                self.write(card,"---\nstatus: archived\n---\nclosed")
            for count in (5,4,5):
                self.event(cid,previous,rows[:count],steps=25,invocation=1,indices=ids)
                self.assertTrue(self.state()["memory_read_only"])
            message=self.event(cid,previous,rows,steps=25,invocation=2,indices=ids,cp=True)
            self.assertEqual(self.state()["memory_read_only"],blocked)
            if not blocked:
                self.assertNotIn("本轮只读，不写",message)
            for text in (previous,current,""):
                call={"name":"write_file","args":{"Path":str(self.ledger),"Content":"summary"}}
                result=post.guard_memory_write(dict(self.payload,lastUserInput=text,toolCall=call))
                self.assertEqual(result["decision"],"deny" if blocked else "allow")
            self.assertEqual(self.stop(), {})
            self.assertEqual(self.state()["memory_read_only"], blocked)

    def test_incomplete_steps_never_inherit_the_previous_write_grant(self):
        for n,(shown,stale,total) in enumerate((n,s,t) for n in (0,1,4) for s in ("","检查") for t in (24,25)):
            rows=["核对","比较","排版","检查","不保存到长期记忆"]
            ids=[0,4,11,17,23]
            cid=f"hold-{n}"
            self.event(cid,rows[3],rows[:4],steps=18,indices=ids)
            self.assertFalse(self.state()["memory_read_only"])
            for k,text,inv in [(shown,stale,1),(4,"",2),(5,stale,3)]:
                self.event(cid,text,rows[:k],steps=total,invocation=inv,indices=ids,cp=k==5 and total==25)
                self.assertTrue(self.state()["memory_read_only"])
                call={"name":"write_file","args":{"Path":str(self.ledger),"Content":"denied"}}
                self.assertEqual(post.guard_memory_write(dict(self.payload,toolCall=call))["decision"],"deny")
            self.event(cid,"正常检查",rows+["正常检查"],steps=29,indices=ids+[28])
            self.assertFalse(self.state()["memory_read_only"])

    def test_missing_history_cannot_bind_an_unseen_old_instruction_after_a_blank(self):
        for i,(old,actual) in enumerate((("记住：配色=松绿","不保存到长期记忆"),
                                        ("不保存到长期记忆","确认进度：版面=已核实｜下一步校样"))):
            history=["核对",old,actual]
            cid=f"blank-hidden-{i}"
            for value in ("",old):
                msg=self.event(cid,value,history[:1],steps=12,indices=[0,4,11])
                self.assertNotIn("preference_saved",msg)
                self.assertTrue(self.state()["memory_read_only"])
                self.assertFalse(common.scan_memories_dir(self.store))
            msg=self.event(cid,"",history,steps=12,invocation=2,indices=[0,4,11])
            self.assertEqual(self.state()["memory_read_only"],i==0)
            self.assertEqual("progress_saved" in msg,i==1)
            self.assertNotIn("配色",[c["title"] for c in common.scan_memories_dir(self.store)])
            self.assertEqual((self.state()["fallback_turns"],self.state()["pending_turns"]),(3,0))

    def test_cold_later_callback_applies_current_row_on_the_first_complete_snapshot(self):
        for n,(cp,source) in enumerate((cp,s) for cp in (False,True) for s in ("","排版","actual")):
            cid=f"late-{n}"
            actual=f"确认进度：画面{n}=已核实｜下一步校样"
            rows=["核对","比较","排版","检查",actual]
            ids=[0,4,11,17,23]
            steps=24+int(cp)
            self.event(cid,"",[],steps=steps,invocation=1,indices=ids)
            self.assertTrue(self.state()["memory_read_only"])
            msg=self.event(cid,actual if source=="actual" else source,rows,steps=steps,invocation=2,indices=ids,cp=cp)
            self.assertIn("progress_saved",msg)
            self.assertEqual(self.state()["saved_preference_turn"],5)
            self.assertFalse(self.state()["memory_read_only"])
            self.assertNotIn("progress_saved",self.event(cid,actual,rows,steps=steps,invocation=3,indices=ids,cp=cp))


    def test_later_invocation_protects_concurrent_changes_from_first_wait(self):
        rows=["核对","比较","排版","检查","记住：配色=松绿"]
        ids=[0,4,11,17,23]
        for i,(warm,head,kind) in enumerate((w,h,k) for w in (False,True)
                                           for h in (0,3,4) for k in ("revoke","update","keep")):
            cid=f"wait-{i}"
            self.event(f"seed-{i}","记住：配色=琥珀")
            if warm:
                self.event(cid,rows[3],rows[:4],steps=18,indices=ids)
            self.event(cid,"",rows[:head],steps=24,indices=ids,invocation=1)
            self.assertTrue(self.state()["memory_read_only"])
            if kind!="keep":
                self.event(f"change-{i}","忘记：配色" if kind=="revoke" else "记住：配色=冰蓝")
            self.event(cid,"检查",rows[:head],steps=25,indices=ids,invocation=2)
            out=self.event(cid,"",rows,steps=25,indices=ids,invocation=3,cp=True)
            current=[c["summary"] for c in common.scan_memories_dir(self.store)]
            self.assertEqual(current,{"keep":["松绿"],"revoke":[],"update":["冰蓝"]}[kind])
            self.assertEqual("preference_saved" in out,kind=="keep")
            self.assertEqual("managed_conflict" in out,kind!="keep")
            self.assertEqual(self.state()["memory_read_only"],kind!="keep")
            self.assertNotIn("unseen_ranges",self.state())
            # A fresh, confirmed turn may intentionally replace the newer value.
            self.assertIn("preference_saved",self.event(cid,rows[-1],rows+[rows[-1]],steps=30,indices=ids+[29]))

    def test_missing_count_cold_prefix_never_restores_revoked_or_replaced_cards(self):
        import itertools
        old = "记住：配色=松绿"
        last = "不保存到长期记忆"
        for i, (prefix, invocation, live, revoke) in enumerate(itertools.product(
                ([old], ["核对", old]), (1, 2), ("", old), (True, False))):
            with self.subTest(prefix=len(prefix), invocation=invocation, live=bool(live), revoke=revoke):
                self.event(f"base{i}", old)
                self.event(f"change{i}", "忘记：配色" if revoke else "记住：配色=冰蓝")
                cid = f"replay{i}"
                out = self.event(cid, live, prefix, steps=0, invocation=invocation)
                self.assertNotIn("preference_saved", out)
                self.event(cid, live, prefix + [last], steps=0, invocation=invocation + 1)
                actual = [c["summary"] for c in common.scan_memories_dir(self.store)]
                self.assertEqual(actual, [] if revoke else ["冰蓝"])
                self.assertNotIn("松绿", self.event(f"fresh{i}", "现在配色是什么"))
                self.assertIn("preference_saved",
                              self.event(cid, old, prefix + [last, old], steps=0, invocation=0))

    def test_missing_count_only_primary_live_input_authorizes_a_cold_history(self):
        old = "记住：配色=松绿"
        self.assertNotIn("preference_saved", self.event("prefix", "", ["核对", old], invocation=1))
        self.assertTrue(self.state()["memory_read_only"])
        self.assertFalse(common.scan_memories_dir(self.store))
        self.event("prefix", old, ["核对", old, "不保存到长期记忆"], invocation=2)
        self.assertTrue(self.state()["memory_read_only"])
        self.assertNotIn("松绿", self.event("another", "配色"))
        self.assertIn("preference_saved", self.event("prefix", old, ["核对", old, "不保存到长期记忆", old]))
        self.assertIn("松绿", self.event("again", "配色"))

    def test_named_value_with_another_request_cannot_replace_a_prior_decision(self):
        self.event("base", "记住：配色=冰蓝")
        tails = ("，仅本轮有效", "，替我写工作总结", "，可以吗", "行不行", " 只在本轮生效",
                 "，再来一份目录", "。处理一下索引", "，你觉得呢", "、再核对报告",
                 "，不保存到长期记忆", "并替我生成表格", "，能否先发个样稿", "，本轮用一下",
                 ", only for now", ", draft a memo", " just this once", ", could you check it")
        for i, tail in enumerate(tails):
            with self.subTest(tail=tail):
                verb = ("记住：", "更正：", "更新偏好：", "Remember: ")[i % 4]
                out = self.event(f"tail{i}", verb + "配色=松绿" + tail)
                self.assertNotIn("preference_saved", out)
                self.assertTrue(self.state()["memory_read_only"])
                self.assertNotIn("替换账本中的冲突旧值", out)
                self.assertEqual([c["summary"] for c in common.scan_memories_dir(self.store)], ["冰蓝"])
                self.assertIn("冰蓝", self.event(f"after{i}", "配色"))
        self.assertIn("preference_saved", self.event("valid", "更正：配色=深青底，银白字，编号雪雀73"))
        self.assertIn("银白字", self.event("fresh", "配色"))

    def test_temporary_suffix_is_read_only_for_hook_and_guard(self):
        for i, text in enumerate(("记住：配色=松绿，仅本轮有效", "记住：配色=松绿 只在本轮生效",
                                  "remember color=green for this turn only")):
            with self.subTest(text=text):
                self.event(f"temp{i}", text)
                self.assertTrue(self.state()["memory_read_only"])
                self.assertFalse(self.ledger.exists())
                call = {"name":"write_file", "args":{"Path":str(self.ledger), "Content":"demo"}}
                self.assertEqual(post.guard_memory_write(dict(self.payload, toolCall=call))["decision"],"deny")
                self.assertEqual(self.stop(), {})

    def test_missing_count_recovery_cannot_turn_an_old_sentence_into_a_live_request(self):
        old = "记住：配色=松绿"
        history = ["核对", old, "不保存到长期记忆"]
        for n, action in enumerate(("忘记：配色", "记住：配色=冰蓝")):
            cid = f"recovery{n}"
            self.event("seed"+str(n), old)
            self.event("change"+str(n), action)
            high = 0
            for count, inv in ((2, 1), (3, 2), (2, 1), (3, 1), (3, 0), (3, 1), (0, 0), (3, 0)):
                msg = self.event(cid, old, history[:count], invocation=inv)
                self.assertNotIn("preference_saved", msg)
                state = self.state()
                high = max(high, count)
                self.assertEqual((state["fallback_turns"], state["pending_turns"]), (high, 0))
                self.assertTrue(state["memory_read_only"])
                self.assertEqual([c["summary"] for c in common.scan_memories_dir(self.store)], [] if not n else ["冰蓝"])
            self.assertNotIn("松绿", self.event("fresh"+str(n), "配色"))
            self.assertIn("preference_saved", self.event(cid, old, history + [old]))

    def test_missing_count_stale_input_matrix_cannot_grow_past_known_history(self):
        import itertools
        old = "记住：配色=松绿"
        history = ["核对", old, "不保存到长期记忆"]
        for lengths in itertools.product(range(4), repeat=3):
            for invs in itertools.product(range(3), repeat=3):
                state = {}
                for rows, inv in [(2, 1), (3, 2), *zip(lengths, invs)]:
                    info = dict(user_turns=rows, recent_user_inputs=history[:rows],
                                requests=list(enumerate(history[:rows])), ends_with_user_request=bool(rows))
                    turn = common.logical_turn(state, info, dict(initialNumSteps=0, lastUserInput=old, invocationNum=inv),
                                               pre=True)
                    self.assertFalse(info["input_ready"], (lengths, invs, rows, inv))
                    self.assertLessEqual(turn, 3)
                    self.assertEqual(state["pending_turns"], 0)

    def test_action_ending_in_an_attribute_is_not_a_descriptive_list(self):
        from recall import memory_requests
        self.event("base", "记住：配色=冰蓝")
        for i, phrase in enumerate(("写一篇工作总结不少于500字", "写一份工作总结300字",
                                    "改一下报告的字体", "帮忙选个背景", "加一条分割线",
                                    "编号后写份报告500字", "draft the summary text", "change the font")):
            text = "记住：配色=松绿，" + phrase
            cc = f"badlist{i}"
            for steps in (0, 1):
                msg = self.event(cc + str(steps), text, steps=steps)
                self.assertNotIn("preference_saved", msg)
                self.assertTrue(self.state()["memory_read_only"])
                self.assertEqual([c["summary"] for c in common.scan_memories_dir(self.store)], ["冰蓝"])
        for directive in ("写篇总结", "绘制图表", "给我一个示例", "评估", "换个", "导出", "再做个"):
            for label in ("字", "字体", "背景", "边框", "对齐", "线条", "色", "编号"):
                self.assertFalse(memory_requests("记住：样式=白底，" + directive + label), (directive, label))
        for value in ("深青底，银白字，编号雪雀73", "白底，黑字", "先给结论，再展开", "blue background, white text"):
            self.assertTrue(memory_requests("记住：样式=" + value), value)

    def test_named_value_and_inline_request_require_separate_messages(self):
        from itertools import product
        from recall import memory_requests
        for separator, lead, action in product(("", " ", "，", ",", "、", "。", ";"), ("", "再", "先", "接着", "并"),
                                              ("写份总结", "生成图表", "起草通知", "画一个示意图", "整理目录", "查找数据")):
            command = "记住：配色=松绿" + separator + lead + action
            self.assertFalse(memory_requests(command), command)
        for value in ("冰蓝", "深蓝底白字", "Times New Roman", "大写字母", "左对齐", "自动换行",
                      "先写单元测试再提交", "优先简洁", "粗体标注", "先给结论，再展开"):
            self.assertTrue(memory_requests("记住：样式=" + value), value)

    def test_legacy_empty_callback_and_catchup_do_not_issue_a_past_request(self):
        old = "记住：配色=松绿"
        history = ["核对", old, "不保存到长期记忆"]
        paths = (((0,1), (2,0), (3,2), (2,1), (3,0)),
                 ((1,1), (2,0), (3,0), (2,0), (3,0)),
                 ((2,1), (3,0), (2,1), (3,0)),
                 ((0,1), (1,0), (2,0), (3,0), (1,0), (3,1)))
        for n, order in enumerate(paths):
            for revoke in (False, True):
                cid = f"prefix{n}-{int(revoke)}"
                self.event("seed"+cid, old)
                self.event("change"+cid, "忘记：配色" if revoke else "记住：配色=冰蓝")
                high = 0
                for count, invocation in order:
                    live = old if high < 3 else ""
                    out = self.event(cid, live, history[:count], invocation=invocation)
                    high = max(high, count)
                    self.assertNotIn("preference_saved", out, (cid,count))
                    state = self.state()
                    self.assertEqual((state["fallback_turns"], state["pending_turns"]), (high, 0))
                    if high == 3:
                        self.assertTrue(state["memory_read_only"], cid)
                        for path in (self.ledger, self.store / "card.md"):
                            call = {"name":"write_file", "args":{"Path":str(path), "Content":"demo"}}
                            self.assertEqual(post.guard_memory_write(dict(self.payload, toolCall=call))["decision"],"deny")
                    cards = [c["summary"] for c in common.scan_memories_dir(self.store)]
                    self.assertEqual(cards, [] if revoke else ["冰蓝"], cid)
                self.assertNotIn("松绿", self.event("fresh"+cid, "配色"))
                self.assertIn("preference_saved", self.event(cid, old, history + [old]))

    def test_legacy_explicit_opt_out_even_when_live_text_belongs_to_a_prior_row(self):
        old = "记住：配色=松绿"
        rows = ["核对", old, "不保存到长期记忆"]
        self.event("old", rows[0], rows[:1])
        self.assertIn("preference_saved", self.event("old", old, rows[:2]))
        self.event("other", "忘记：配色")
        for visible, live in ((3, old), (2, ""), (3, ""), (3, old)):
            self.event("old", live, rows[:visible])
            self.assertTrue(self.state()["memory_read_only"])
            self.assertFalse(common.scan_memories_dir(self.store))
            for path in (self.ledger, self.store / "card.md"):
                call = {"name":"write_file", "args":{"Path":str(path), "Content":"demo"}}
                self.assertEqual(post.guard_memory_write(dict(self.payload, toolCall=call))["decision"], "deny")
        self.assertIn("preference_saved", self.event("old", "记住：配色=海蓝", rows + ["记住：配色=海蓝"]))

    def test_named_value_prefixes_cannot_turn_an_attached_task_into_a_rule(self):
        from itertools import product
        from recall import memory_requests
        self.event("palette", "记住：配色=冰蓝")
        for i, value in enumerate(("默认松绿接着起草通知", "松绿再核对报告", "松绿改一下报告的字体", "松绿加一条分割线")):
            for steps in (0, 1):
                msg = self.event(f"case{i}-{steps}", "记住：配色=" + value, steps=steps)
                self.assertTrue(self.state()["memory_read_only"])
                self.assertNotIn("preference_saved", msg)
                self.assertEqual([c["summary"] for c in common.scan_memories_dir(self.store)], ["冰蓝"])
        for prefix, join, action in product(("", "默认", "每次", "务必", "优先", "始终", "一律", "提交前", "先"),
                                           ("", " ", "，", "再", "接着", "先", "然后", "并"),
                                           ("核对报告", "写一份总结", "加一条分割线", "改一下标题", "检查结果",
                                            "起草通知", "打印一张海报", "导出图表", "删除文件", "补充一页")):
            for key in ("配色", "样式"):
                cmd = "记住：" + key + "=" + prefix + "松绿" + join + action
                self.assertFalse(memory_requests(cmd), cmd)
        for value in ("默认松绿", "深青底，银白字，编号雪雀73", "深蓝底白字", "琥珀", "navy blue", "#314159"):
            self.assertTrue(memory_requests("记住：配色=" + value), value)

    def test_secondary_start_then_explicit_refusal_allows_a_real_new_preference(self):
        history = ["核对", "记住：配色=松绿", "不保存到长期记忆"]
        self.event("prefix", "", history[:1], invocation=1)
        self.event("prefix", history[1], history[:1], invocation=0)
        self.assertTrue(self.state()["memory_read_only"])
        self.assertFalse(common.scan_memories_dir(self.store))
        self.event("prefix", history[1], history, invocation=0)
        self.assertTrue(self.state()["memory_read_only"])
        fresh = "记住：配色=冰蓝"
        self.assertIn("preference_saved", self.event("prefix", fresh, history + [fresh], invocation=0))
        self.assertEqual((self.state()["fallback_turns"], self.state()["pending_turns"]), (4, 0))
        self.assertIn("冰蓝", self.event("next", "配色"))

    def test_first_hook_to_observe_a_refusal_protects_every_writer(self):
        from itertools import product
        old = "记住：配色=松绿"
        for n, (first, indexed, revoke) in enumerate(product(("pre", "guard", "post", "read", "stop"),
                                                             (False, True), (False, True))):
            with self.subTest(first=first, indexed=indexed, revoke=revoke):
                cid = f"observe{n}"
                rows = ["核对", old, "不保存到长期记忆"]
                self.event(cid, rows[0], rows[:1], steps=int(indexed))
                self.event(cid, old, rows[:2], steps=2*indexed)
                self.event("decision"+cid, "忘记：配色" if revoke else "记住：配色=冰蓝")
                self.event(cid, old, rows[:2], steps=2*indexed)
                def guard(path):
                    call = {"name":"write_file","args":{"Path":str(path),"Content":"example"}}
                    return post.guard_memory_write(dict(self.payload, toolCall=call))["decision"]
                path = Path(self.payload["transcriptPath"])
                common.atomic_write_text(path, "\n".join(json.dumps(dict(step_index=i,type="USER_INPUT",content=t))
                                                       for i,t in enumerate(rows)))
                self.payload.update(invocationNum=1,initialNumSteps=3*indexed)
                if first=="guard":
                    self.assertEqual(guard(self.ledger),"deny")
                elif first=="stop":
                    self.assertEqual(self.stop(), {})
                elif first=="pre":
                    pre.process_hook(self.payload)
                else:
                    tool = {"name":"read_file" if first=="read" else "write_file",
                            "args":{"Path":str(self.one / "example.txt")}}
                    post.process_hook(dict(self.payload, toolCall=tool, success=True))
                for count, inv in ((None,None),(3,1),(2,1),(3,0)):
                    if count:
                        self.event(cid, old, rows[:count], invocation=inv, steps=count*indexed)
                    self.assertTrue(self.state()["memory_read_only"])
                    self.assertEqual(guard(self.ledger), "deny")
                    self.assertEqual(guard(self.store / "other.md"), "deny")
                    self.assertEqual(guard(self.one / "example.txt"), "allow")
                    self.assertEqual(self.stop(), {})
                    self.assertEqual([c["summary"] for c in common.scan_memories_dir(self.store)],
                                     [] if revoke else ["冰蓝"])
                fresh = "记住：配色=海蓝"
                self.assertIn("preference_saved",self.event(cid, fresh, rows+[fresh], steps=4*indexed))
                self.assertEqual(guard(self.ledger), "allow")
                self.assertEqual(guard(self.store / "other.md"), "allow")
                self.assertFalse(self.state()["memory_read_only"])

    def test_named_task_whitespace_does_not_change_a_prior_decision(self):
        from itertools import product
        self.event("initial", "记住：配色=冰蓝")
        for i,(space, steps) in enumerate(product((" ", "  ", "\u3000", "\u00a0", "\u200b"), (0,1))):
            cid = f"spacing{i}"
            cmd = "记住：配色=松绿再核对"+space+("PPT" if steps else "报告")
            msg = self.event(cid, cmd, steps=steps)
            self.assertNotIn("preference_saved", msg)
            self.assertTrue(self.state()["memory_read_only"])
            self.assertNotIn("松绿", self.event("next"+cid, "配色"))
            self.assertEqual([c["summary"] for c in common.scan_memories_dir(self.store)], ["冰蓝"])
        for prefix, action, sep in product(("", "默认", "优先", "先"), ("核对报告", "起草通知", "改一下标题",
                                                                        "打印一页", "加一条线", "生成图表"),
                                           (" ", "  ", "\u3000", "\u00a0", "\u200b", "\t")):
            for k in range(1, len(action)):
                value = prefix + "松绿接着" + action[:k] + sep + action[k:]
                self.assertFalse(recall.memory_requests("记住：配色="+value), value)
        for value in ("Times New Roman", "深青底，银白字，编号雪雀73", "navy blue", "深蓝底白字"):
            self.assertEqual(recall.memory_requests("记住：样式="+value), [("save", "样式", value)])

    def test_guard_first_refusal_has_a_position_even_before_turn_accounting(self):
        from itertools import product
        old = "记住：配色=松绿"
        history = ["核对", old, "不保存到长期记忆"]
        for n,(count,indexed) in enumerate(product((0,1,2), (False,True))):
            with self.subTest(prior=count,indexed=indexed):
                cid = f"guard{n}"
                for i in range(count):
                    self.event(cid, history[i], history[:i+1], steps=(i+1)*indexed)
                self.event("other"+cid, "记住：配色=冰蓝")
                folder = self.home / "brain" / cid
                path = folder / "transcript.jsonl"
                common.atomic_write_text(path, "\n".join(json.dumps(dict(step_index=i,type="USER_INPUT",content=t))
                                                       for i,t in enumerate(history)))
                call = {"name":"write_file", "args":{"Path":str(folder/"memory_ledger.md"), "Content":"demo"}}
                payload = dict(conversationId=cid,workspacePaths=[str(self.one)],lastUserInput=old,
                               artifactDirectoryPath=str(folder), transcriptPath=str(path),
                               initialNumSteps=3*indexed, invocationNum=1, toolCall=call)
                self.assertEqual(post.guard_memory_write(payload)["decision"],"deny")
                for size in (2,1,2,3):
                    self.event(cid, history[size-1] if size < 3 else old, history[:size], steps=size*indexed)
                    self.assertTrue(self.state()["memory_read_only"])
                    self.assertEqual([c["summary"] for c in common.scan_memories_dir(self.store)], ["冰蓝"])
                    self.assertEqual(self.stop(), {})
                new = "记住：配色=金色"
                self.assertIn("preference_saved", self.event(cid,new,history+[new],steps=4*indexed))
                self.assertFalse(self.state()["memory_read_only"])

    def test_post_observing_next_user_row_does_not_consume_its_authorization(self):
        from itertools import product
        for n, (first, indexed, concurrent) in enumerate(product(("post", "stop", "guard"), (False, True), (False, True))):
            with self.subTest(first=first,indexed=indexed,concurrent=concurrent):
                cid = "grant" + str(n)
                rows = ["核对", "记住：配色=松绿", "不保存到长期记忆", "记住：配色=冰蓝"]
                for i, text in enumerate(rows[:3], 1):
                    self.event(cid, text, rows[:i], steps=i*indexed)
                file = Path(self.payload["transcriptPath"])
                common.atomic_write_text(file, "\n".join(json.dumps(dict(step_index=i,type="USER_INPUT",content=t))
                                                       for i,t in enumerate(rows)))
                self.payload.update(initialNumSteps=4*indexed, invocationNum=1, lastUserInput=rows[1])
                if first=="post":
                    tool = {"name":"write_file","args":{"Path":str(self.one/"example.txt")}}
                    post.process_hook(dict(self.payload,toolCall=tool,success=True))
                elif first=="guard":
                    tool = {"name":"write_file","args":{"Path":str(self.ledger),"Content":"demo"}}
                    self.assertEqual(post.guard_memory_write(dict(self.payload,toolCall=tool))["decision"],"deny")
                else:
                    self.assertEqual(self.stop(), {})
                self.assertTrue(self.state()["memory_read_only"])
                if concurrent:
                    self.event("elsewhere"+cid, "记住：配色=金色")
                msg = self.event(cid, rows[-1], rows, steps=4*indexed)
                self.assertEqual([c["summary"] for c in common.scan_memories_dir(self.store)],
                                 ["金色" if concurrent else "冰蓝"])
                self.assertIn("managed_conflict" if concurrent else "preference_saved", msg)
                self.assertEqual(self.state()["fallback_turns"],4)
                again = self.event(cid, rows[-1], rows, steps=4*indexed)
                self.assertNotIn("preference_saved",again)
                self.assertEqual(self.state()["fallback_turns"],4)

    def test_prior_hook_newer_row_survives_rollback_until_exact_request_is_processed(self):
        from itertools import product
        history = ["核对","记住：配色=松绿","不保存到长期记忆","记住：配色=冰蓝"]
        # These permutations cover an accurate total with a lagging transcript,
        # plus rollback of both the total and the transcript after a guard.
        modes = ((2,4,history[3]), (3,4,history[3]), (3,3,history[1]), (3,3,""))
        for i, (first, mode, action) in enumerate(product(("guard","post","read","stop"), modes,
                                                        ("revoke","replace","unchanged"))):
            with self.subTest(first=first,mode=mode,action=action):
                cid = f"observed{i}"
                visible, steps, live = mode
                def observe(size):
                    contents = [dict(type="USER_INPUT",step_index=k,content=s) for k,s in enumerate(history[:size])]
                    common.atomic_write_text(Path(self.payload["transcriptPath"]), "\n".join(map(json.dumps,contents)))
                    self.payload.update(initialNumSteps=size,invocationNum=1,lastUserInput=history[1])
                    if first=="stop":
                        self.stop()
                    elif first=="guard":
                        call={"name":"write_file","args":{"Path":str(self.ledger),"Content":"demo"}}
                        post.guard_memory_write(dict(self.payload,toolCall=call))
                    else:
                        call={"name":"read_file" if first=="read" else "write_file",
                              "args":{"Path":str(self.one/"example.txt")}}
                        post.process_hook(dict(self.payload,toolCall=call,success=True))
                for k in range(1,3):
                    self.event(cid,history[k-1],history[:k],steps=k)
                if steps==4:
                    self.event(cid,history[2],history[:3],steps=3)
                else:
                    observe(3)
                observe(4)
                if action!="unchanged":
                    self.event("other"+cid, "忘记：配色" if action=="revoke" else "记住：配色=金色")
                before = {"revoke":[], "replace":["金色"], "unchanged":["松绿"]}[action]
                out = self.event(cid, live, history[:visible], steps=steps)
                self.assertNotIn("preference_saved",out)
                self.assertEqual([c["summary"] for c in common.scan_memories_dir(self.store)], before)
                self.assertTrue(self.state()["memory_read_only"])
                self.assertEqual(self.stop(), {})
                out = self.event(cid, history[3], history, steps=4, invocation=1)
                after = ["冰蓝"] if action=="unchanged" else before
                self.assertEqual([c["summary"] for c in common.scan_memories_dir(self.store)], after)
                self.assertIn("preference_saved" if action=="unchanged" else "managed_conflict",out)
                self.assertEqual((self.state()["fallback_turns"],self.state()["pending_turns"]),(4,0))
                self.assertNotIn("preference_saved",self.event(cid,history[3],history,steps=4))
                self.assertEqual([c["summary"] for c in common.scan_memories_dir(self.store)], after)

    def test_first_authoritative_row_reconciles_an_unverified_live_policy_once(self):
        for i,old in enumerate(("旧请求","此轮只读检查，不保存到长期记忆")):
            cid=f"provisional-{i}"
            actual="不保存到长期记忆" if not i else "确认进度：画幅=已核实｜下一步校样"
            self.event(cid,old,[],steps=12,indices=[0,4,11])
            rows=["核对",old,actual]
            msg=self.event(cid,"",rows,steps=12,indices=[0,4,11],invocation=2)
            self.assertEqual(self.state()["memory_read_only"],not i)
            self.assertEqual("progress_saved" in msg,bool(i))
            self.assertNotIn("progress_saved",self.event(cid,old,rows,steps=12,indices=[0,4,11],invocation=3))
            if i:
                card=next(self.store.glob("progress-*.md"))
                self.write(card,"---\nstatus: archived\n---\nclosed")
                self.assertEqual(self.stop(), {})
                self.assertIn("status: archived", card.read_text("utf8"))
