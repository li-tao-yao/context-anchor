"""Comprehensive unit and integration tests for Context Anchor."""

from __future__ import annotations

import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import common  # noqa: E402
import recall  # noqa: E402
from common import DEFAULT_LEDGER_TEMPLATE, atomic_write_text, is_template_only, load_registry  # noqa: E402
from post_tool_use import guard_memory_write, process_hook as post_hook  # noqa: E402
from stop_hook import process_hook as stop_hook  # noqa: E402
from ledger_tool import main as ledger_main  # noqa: E402
from pre_invocation import process_hook  # noqa: E402


def write_transcript(path: Path, steps: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(step, ensure_ascii=False) for step in steps]
    atomic_write_text(path, "\n".join(lines) + ("\n" if lines else ""))


def build_linear_steps(user_turns: int, start_step: int = 0, checkpoints_at: list[int] | None = None) -> list[dict]:
    checkpoints_set = set(checkpoints_at or [])
    steps: list[dict] = []
    idx = start_step
    for turn in range(1, user_turns + 1):
        steps.append(
            {
                "step_index": idx,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "content": f"User turn {turn}",
            }
        )
        idx += 1
        if turn in checkpoints_set:
            steps.append(
                {
                    "step_index": idx,
                    "source": "SYSTEM",
                    "type": "CHECKPOINT",
                    "status": "DONE",
                    "content": "Compacted checkpoint",
                }
            )
            idx += 1
        if turn < user_turns:
            steps.append(
                {
                    "step_index": idx,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "content": f"Assistant turn {turn}",
                }
            )
            idx += 1
    return steps


class ContextAnchorTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = common.RetryingTemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data_dir = self.root / "state"
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.old_env = os.environ.get("CONTEXT_ANCHOR_DATA_DIR")
        os.environ["CONTEXT_ANCHOR_DATA_DIR"] = str(self.data_dir)

    def tearDown(self) -> None:
        if self.old_env is None:
            os.environ.pop("CONTEXT_ANCHOR_DATA_DIR", None)
        else:
            os.environ["CONTEXT_ANCHOR_DATA_DIR"] = self.old_env

    def _conv_dirs(self, conv_id: str) -> tuple[Path, Path]:
        art = self.root / "brain" / conv_id
        art.mkdir(parents=True, exist_ok=True)
        tr = art / ".system_generated" / "logs" / "transcript.jsonl"
        return art, tr

    def _payload(
        self,
        conv_id: str,
        art: Path,
        tr: Path,
        workspace: Path | None = None,
        initial_num_steps: int = 0,
        invocation_num: int = 0,
        last_user_input: str = "hello",
    ) -> dict:
        return {
            "conversationId": conv_id,
            "workspacePaths": [str(workspace)] if workspace is not None else [],
            "transcriptPath": str(tr),
            "artifactDirectoryPath": str(art),
            "initialNumSteps": initial_num_steps,
            "invocationNum": invocation_num,
            "lastUserInput": last_user_input,
        }

    def _set_user_config(self, cfg: dict) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self.data_dir / "config.json", json.dumps(cfg))

    def _assert_valid_injection(self, res: dict) -> str:
        self.assertIn("injectSteps", res)
        sys_msg = res["injectSteps"][0]["systemMessage"]
        self.assertNotIn("metadata", sys_msg, "systemMessage.metadata must be omitted to avoid host panic")
        return sys_msg["systemMessage"]

    def test_01_auto_start_turn_1_and_subagent_skip(self) -> None:
        self._set_user_config({"activation_mode": "eager"})
        art, tr = self._conv_dirs("conv-autostart")
        steps1 = build_linear_steps(1)
        write_transcript(tr, steps1)
        res1_a = process_hook(
            self._payload("conv-autostart", art, tr, self.workspace, initial_num_steps=len(steps1)),
            plugin_root=REPO_ROOT,
            data_dir=self.data_dir,
        )
        msg = self._assert_valid_injection(res1_a)
        self.assertIn("triggers=initialized,changed", msg)
        self.assertTrue((art / "memory_ledger.md").is_file())
        self.assertTrue(is_template_only((art / "memory_ledger.md").read_text(encoding="utf-8")))

        # Second invocation on same turn -> silent
        res1_b = process_hook(
            self._payload("conv-autostart", art, tr, self.workspace, initial_num_steps=len(steps1) + 1, invocation_num=1),
            plugin_root=REPO_ROOT,
            data_dir=self.data_dir,
        )
        self.assertEqual(res1_b, {})

        # Subagent (0 user turns, empty lastUserInput) -> skipped completely
        sub_art, sub_tr = self._conv_dirs("subagent-conv")
        write_transcript(sub_tr, [])
        res_sub = process_hook(
            self._payload("subagent-conv", sub_art, sub_tr, self.workspace, initial_num_steps=0, last_user_input=""),
            plugin_root=REPO_ROOT,
            data_dir=self.data_dir,
        )
        self.assertEqual(res_sub, {})
        self.assertFalse((sub_art / "memory_ledger.md").exists())
        reg = load_registry(self.data_dir)
        self.assertFalse(any(c["conversationId"] == "subagent-conv" for c in reg["conversations"]))

    def test_02_auto_detect_turns_5_and_9(self) -> None:
        self._set_user_config({"auto_start": False, "activation_mode": "eager"})
        art, tr = self._conv_dirs("conv-autodetect")
        for turn in range(1, 10):
            steps = build_linear_steps(turn)
            write_transcript(tr, steps)
            payload = self._payload("conv-autodetect", art, tr, self.workspace, initial_num_steps=len(steps))
            result = process_hook(payload)
            if turn in (5, 9):
                message = self._assert_valid_injection(result)
                self.assertIn(f"auto-detect | turn={turn}", message)
                self.assertIn(str(art / "memory_ledger.md"), message)
            else:
                self.assertEqual(result, {})
            self.assertEqual(process_hook(dict(payload, invocationNum=1)), {})
        self.assertFalse((art / "memory_ledger.md").exists())


    def test_03_manual_ledger_delta_and_periodic_4_turn_reanchor(self) -> None:
        self._set_user_config({"activation_mode": "eager"})
        art, tr = self._conv_dirs("conv-manual")
        ledger = art / "memory_ledger.md"
        atomic_write_text(ledger, DEFAULT_LEDGER_TEMPLATE + "\n- Response cache: 100 entries\n")

        steps_2 = build_linear_steps(2)
        write_transcript(tr, steps_2)
        res2 = process_hook(
            self._payload("conv-manual", art, tr, self.workspace, initial_num_steps=len(steps_2)),
            plugin_root=REPO_ROOT,
            data_dir=self.data_dir,
        )
        msg2 = self._assert_valid_injection(res2)
        self.assertIn("triggers=changed", msg2)

        for turn in range(3, 6):
            steps = build_linear_steps(turn)
            write_transcript(tr, steps)
            res = process_hook(
                self._payload("conv-manual", art, tr, self.workspace, initial_num_steps=len(steps)),
                plugin_root=REPO_ROOT,
                data_dir=self.data_dir,
            )
            self.assertEqual(res, {}, f"Turn {turn} unchanged should not stack duplicate injections")

        steps_6 = build_linear_steps(6)
        write_transcript(tr, steps_6)
        res6 = process_hook(
            self._payload("conv-manual", art, tr, self.workspace, initial_num_steps=len(steps_6)),
            plugin_root=REPO_ROOT,
            data_dir=self.data_dir,
        )
        msg6 = self._assert_valid_injection(res6)
        self.assertIn("triggers=reanchor", msg6)

    def test_04_ledger_modification_triggers_immediate_delta_injection(self) -> None:
        art, tr = self._conv_dirs("conv-delta")
        ledger = art / "memory_ledger.md"
        atomic_write_text(ledger, DEFAULT_LEDGER_TEMPLATE + "\n- Version: v1\n")
        write_transcript(tr, build_linear_steps(2))
        res2 = process_hook(self._payload("conv-delta", art, tr, self.workspace), plugin_root=REPO_ROOT, data_dir=self.data_dir)
        self._assert_valid_injection(res2)

        write_transcript(tr, build_linear_steps(3))
        res3_a = process_hook(self._payload("conv-delta", art, tr, self.workspace), plugin_root=REPO_ROOT, data_dir=self.data_dir)
        self.assertEqual(res3_a, {})

        atomic_write_text(ledger, DEFAULT_LEDGER_TEMPLATE + "\n- Version: v2\n")
        res3_b = process_hook(
            self._payload("conv-delta", art, tr, self.workspace, invocation_num=1),
            plugin_root=REPO_ROOT,
            data_dir=self.data_dir,
        )
        msg3_b = self._assert_valid_injection(res3_b)
        self.assertIn("- Version: v2", msg3_b)
        self.assertIn("triggers=changed", msg3_b)

    def test_05_compaction_checkpoint_triggers_immediate_injection(self) -> None:
        art, tr = self._conv_dirs("conv-compact")
        ledger = art / "memory_ledger.md"
        atomic_write_text(ledger, DEFAULT_LEDGER_TEMPLATE + "\n- Request timeout: 20 ms\n")

        write_transcript(tr, build_linear_steps(3))
        res3 = process_hook(self._payload("conv-compact", art, tr, self.workspace), plugin_root=REPO_ROOT, data_dir=self.data_dir)
        self._assert_valid_injection(res3)

        write_transcript(tr, build_linear_steps(4, checkpoints_at=[3]))
        res4 = process_hook(self._payload("conv-compact", art, tr, self.workspace), plugin_root=REPO_ROOT, data_dir=self.data_dir)
        msg4 = self._assert_valid_injection(res4)
        self.assertIn("triggers=compacted", msg4)

        write_transcript(tr, build_linear_steps(5, checkpoints_at=[3]))
        res5 = process_hook(self._payload("conv-compact", art, tr, self.workspace), plugin_root=REPO_ROOT, data_dir=self.data_dir)
        self.assertEqual(res5, {})

    def test_06_promoted_btw_fork_inheritance_and_isolation(self) -> None:
        parent_art, parent_tr = self._conv_dirs("parent-conv")
        parent_ledger = parent_art / "memory_ledger.md"
        atomic_write_text(parent_ledger, DEFAULT_LEDGER_TEMPLATE + "\n- Parent decision: Use the stable API\n")
        parent_steps = build_linear_steps(10)
        write_transcript(parent_tr, parent_steps)
        process_hook(
            self._payload("parent-conv", parent_art, parent_tr, self.workspace, initial_num_steps=len(parent_steps)),
            plugin_root=REPO_ROOT,
            data_dir=self.data_dir,
        )

        child_art, child_tr = self._conv_dirs("child-conv")
        child_steps = build_linear_steps(1, start_step=81)
        write_transcript(child_tr, child_steps)
        res_child = process_hook(
            self._payload("child-conv", child_art, child_tr, self.workspace, initial_num_steps=84),
            plugin_root=REPO_ROOT,
            data_dir=self.data_dir,
        )
        child_ledger = child_art / "memory_ledger.md"
        self.assertTrue(child_ledger.is_file(), "Child conversation should inherit memory_ledger.md")
        msg_child = self._assert_valid_injection(res_child)
        self.assertIn("triggers=inherited,changed", msg_child)
        self.assertIn("Use the stable API", msg_child)

        atomic_write_text(child_ledger, child_ledger.read_text(encoding="utf-8") + "\n- Child update: JSON adapter\n")
        self.assertNotIn("JSON adapter", parent_ledger.read_text(encoding="utf-8"))

    def test_07_pre_ledger_btw_promotion_preserves_turn_count_when_opt_out(self) -> None:
        self._set_user_config({"auto_start": False, "activation_mode": "eager"})
        parent_art, parent_tr = self._conv_dirs("parent-pre")
        parent_steps = build_linear_steps(3)
        write_transcript(parent_tr, parent_steps)
        res_p = process_hook(
            self._payload("parent-pre", parent_art, parent_tr, self.workspace, initial_num_steps=len(parent_steps)),
            plugin_root=REPO_ROOT,
            data_dir=self.data_dir,
        )
        self.assertEqual(res_p, {})

        child_art, child_tr = self._conv_dirs("child-pre")
        write_transcript(child_tr, build_linear_steps(1, start_step=12))
        res_c1 = process_hook(
            self._payload("child-pre", child_art, child_tr, self.workspace, initial_num_steps=14),
            plugin_root=REPO_ROOT,
            data_dir=self.data_dir,
        )
        self.assertEqual(res_c1, {})

        write_transcript(child_tr, build_linear_steps(2, start_step=12))
        res_c2 = process_hook(
            self._payload("child-pre", child_art, child_tr, self.workspace, initial_num_steps=16),
            plugin_root=REPO_ROOT,
            data_dir=self.data_dir,
        )
        msg_c2 = self._assert_valid_injection(res_c2)
        self.assertIn("auto-detect | turn=5", msg_c2)

    def test_08_unrelated_new_conversation_does_not_inherit_session_ledger(self) -> None:
        self._set_user_config({"auto_start": False, "activation_mode": "eager"})
        art1, tr1 = self._conv_dirs("conv-one")
        atomic_write_text(art1 / "memory_ledger.md", DEFAULT_LEDGER_TEMPLATE + "\n- Secret-only-for-conv-one\n")
        write_transcript(tr1, build_linear_steps(3))
        process_hook(self._payload("conv-one", art1, tr1, self.workspace, initial_num_steps=5), plugin_root=REPO_ROOT, data_dir=self.data_dir)

        art2, tr2 = self._conv_dirs("conv-two")
        write_transcript(tr2, build_linear_steps(1, start_step=0))
        res2 = process_hook(self._payload("conv-two", art2, tr2, self.workspace, initial_num_steps=1), plugin_root=REPO_ROOT, data_dir=self.data_dir)
        self.assertEqual(res2, {})
        self.assertFalse((art2 / "memory_ledger.md").exists())

    def test_09_project_pinned_ledger_loads_in_new_conversation(self) -> None:
        pinned = self.workspace / ".agents" / "context-anchor" / "memory_ledger.md"
        pinned.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(pinned, DEFAULT_LEDGER_TEMPLATE + "\n- Project Standard: UTF-8\n")

        art, tr = self._conv_dirs("conv-proj")
        write_transcript(tr, build_linear_steps(1, start_step=0))
        res = process_hook(self._payload("conv-proj", art, tr, self.workspace, initial_num_steps=1), plugin_root=REPO_ROOT, data_dir=self.data_dir)
        msg = self._assert_valid_injection(res)
        self.assertIn("mode=project", msg)
        self.assertIn("UTF-8", msg)

    def test_10_paused_ledger_returns_empty(self) -> None:
        art, tr = self._conv_dirs("conv-paused")
        ledger = art / "memory_ledger.md"
        atomic_write_text(ledger, "<!-- context-anchor: paused -->\n" + DEFAULT_LEDGER_TEMPLATE)
        write_transcript(tr, build_linear_steps(8))
        res = process_hook(self._payload("conv-paused", art, tr, self.workspace), plugin_root=REPO_ROOT, data_dir=self.data_dir)
        self.assertEqual(res, {})

    def test_11_oversize_ledger_triggers_warning(self) -> None:
        art, tr = self._conv_dirs("conv-big")
        ledger = art / "memory_ledger.md"
        many_lines = "\n".join(f"- Line {i}" for i in range(1, 140))
        atomic_write_text(ledger, DEFAULT_LEDGER_TEMPLATE + "\n" + many_lines + "\n")
        write_transcript(tr, build_linear_steps(1))
        res = process_hook(self._payload("conv-big", art, tr, self.workspace), plugin_root=REPO_ROOT, data_dir=self.data_dir)
        msg = self._assert_valid_injection(res)
        self.assertIn("WARNING: Ledger exceeds limit", msg)

    def test_12_pure_text_conversation_and_btw_inheritance(self) -> None:
        p_art, p_tr = self._conv_dirs("text-parent")
        atomic_write_text(p_art / "memory_ledger.md", DEFAULT_LEDGER_TEMPLATE + "\n- Tone: Concise changelog\n")
        write_transcript(p_tr, build_linear_steps(7))
        res_p = process_hook(
            self._payload("text-parent", p_art, p_tr, workspace=None, initial_num_steps=13),
            plugin_root=REPO_ROOT,
            data_dir=self.data_dir,
        )
        self._assert_valid_injection(res_p)

        c_art, c_tr = self._conv_dirs("text-child")
        write_transcript(c_tr, build_linear_steps(1, start_step=25))
        res_c = process_hook(
            dict(self._payload("text-child", c_art, c_tr, workspace=None, initial_num_steps=27),
                 parentConversationId="text-parent"),
            plugin_root=REPO_ROOT,
            data_dir=self.data_dir,
        )
        self.assertTrue((c_art / "memory_ledger.md").is_file())
        msg_c = self._assert_valid_injection(res_c)
        self.assertIn("Concise changelog", msg_c)

    def test_13_fail_open_on_malformed_json_and_missing_fields(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "pre_invocation.py")],
            input=b"{broken-json",
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.decode("utf-8").strip(), "{}")

        res_empty = process_hook({}, plugin_root=REPO_ROOT, data_dir=self.data_dir)
        self.assertEqual(res_empty, {})

    def test_14_ledger_tool_subcommands(self) -> None:
        art, _ = self._conv_dirs("tool-conv")
        session_ledger = art / "memory_ledger.md"

        self.assertEqual(ledger_main(["init", "--target", str(session_ledger)]), 0)
        self.assertTrue(session_ledger.is_file())
        self.assertEqual(ledger_main(["check", "--target", str(session_ledger)]), 1)

        self.assertEqual(
            ledger_main(["pin", "--workspace", str(self.workspace), "--session-ledger", str(session_ledger)]),
            0,
        )
        pinned = self.workspace / ".agents" / "context-anchor" / "memory_ledger.md"
        self.assertTrue(pinned.is_file())

        self.assertEqual(ledger_main(["pause", "--target", str(pinned)]), 0)
        self.assertIn("paused", pinned.read_text(encoding="utf-8"))
        self.assertEqual(ledger_main(["resume", "--target", str(pinned)]), 0)
        self.assertNotIn("paused", pinned.read_text(encoding="utf-8"))

        self.assertEqual(ledger_main(["status", "--artifact-dir", str(art), "--workspace", str(self.workspace)]), 0)

        self.assertEqual(
            ledger_main(["unpin", "--workspace", str(self.workspace), "--session-ledger", str(session_ledger)]),
            0,
        )
        self.assertFalse(pinned.exists())
        self.assertTrue(session_ledger.is_file())

    def test_15_windows_cmd_utf8_subprocess_smoke(self) -> None:
        art, tr = self._conv_dirs("conv-utf8")
        ledger = art / "memory_ledger.md"
        atomic_write_text(
            ledger,
            DEFAULT_LEDGER_TEMPLATE + "\n- 缓存容量为 120 项，保留 UTF-8 编码\n",
        )
        write_transcript(tr, build_linear_steps(2))
        payload = self._payload("conv-utf8", art, tr, self.workspace, initial_num_steps=3)

        if os.name == "nt":
            cmd = ["cmd", "/c", "python", "./scripts/pre_invocation.py"]
        else:
            cmd = [sys.executable, "./scripts/pre_invocation.py"]

        env = dict(os.environ)
        env["CONTEXT_ANCHOR_DATA_DIR"] = str(self.data_dir)
        env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env["PATH"]
        proc = subprocess.run(
            cmd,
            cwd=str(REPO_ROOT),
            input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            capture_output=True,
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr.decode("utf-8", errors="replace"))
        parsed = json.loads(proc.stdout.decode("utf-8"))
        text = self._assert_valid_injection(parsed)
        self.assertIn("缓存容量为 120 项", text)

    def test_16_btw_from_ledgerless_main_does_not_steal_sibling_btw_ledger(self) -> None:
        # Main conversation M at step 518 (9 user turns), has no ledger yet
        m_art, m_tr = self._conv_dirs("main-1d7")
        m_steps = build_linear_steps(9, start_step=502)  # ends at step 518
        write_transcript(m_tr, m_steps)
        self._set_user_config({"auto_start": False, "activation_mode": "eager"})
        process_hook(self._payload("main-1d7", m_art, m_tr, self.workspace, initial_num_steps=519), plugin_root=REPO_ROOT, data_dir=self.data_dir)

        # Sibling /btw B1 forked earlier at 506..577 WITH its own plugin-repair ledger
        self._set_user_config({"auto_start": True, "activation_mode": "eager"})
        b1_art, b1_tr = self._conv_dirs("btw-5a2")
        atomic_write_text(b1_art / "memory_ledger.md", DEFAULT_LEDGER_TEMPLATE + "\n- Sibling-Only-Fix-Plugin\n")
        b1_steps = build_linear_steps(2, start_step=506)
        b1_steps[-1]["step_index"] = 577
        write_transcript(b1_tr, b1_steps)
        process_hook(self._payload("btw-5a2", b1_art, b1_tr, self.workspace, initial_num_steps=578), plugin_root=REPO_ROOT, data_dir=self.data_dir)

        # New /btw B2 opens from main M at step 520
        b2_art, b2_tr = self._conv_dirs("btw-f93")
        write_transcript(b2_tr, build_linear_steps(1, start_step=520))
        res_b2 = process_hook(self._payload("btw-f93", b2_art, b2_tr, self.workspace, initial_num_steps=521), plugin_root=REPO_ROOT, data_dir=self.data_dir)
        msg_b2 = self._assert_valid_injection(res_b2)
        self.assertNotIn("Sibling-Only-Fix-Plugin", msg_b2)
        self.assertIn("triggers=initialized,changed", msg_b2)

        b2_state = json.loads((self.data_dir / "conversations" / "btw-f93.json").read_text(encoding="utf-8"))
        self.assertEqual(b2_state.get("inherited_from"), "main-1d7")
        self.assertEqual(b2_state.get("inherited_base_turns"), 9)

    def test_17_discarded_btw_never_pollutes_main_or_future_btw(self) -> None:
        m_art, m_tr = self._conv_dirs("main-clean")
        m_ledger = m_art / "memory_ledger.md"
        atomic_write_text(m_ledger, DEFAULT_LEDGER_TEMPLATE + "\n- Spec-Main: JSON v3\n")
        write_transcript(m_tr, build_linear_steps(4, start_step=0))  # ends at step 6
        process_hook(self._payload("main-clean", m_art, m_tr, self.workspace, initial_num_steps=7), plugin_root=REPO_ROOT, data_dir=self.data_dir)

        # Throwaway /btw B1 edits its own copy with Dead-End-Experiment and stops
        b1_art, b1_tr = self._conv_dirs("btw-discard")
        write_transcript(b1_tr, build_linear_steps(1, start_step=8))
        process_hook(self._payload("btw-discard", b1_art, b1_tr, self.workspace, initial_num_steps=9), plugin_root=REPO_ROOT, data_dir=self.data_dir)
        b1_ledger = b1_art / "memory_ledger.md"
        atomic_write_text(b1_ledger, b1_ledger.read_text(encoding="utf-8") + "\n- Dead-End-Experiment\n")
        write_transcript(b1_tr, build_linear_steps(2, start_step=8))
        process_hook(self._payload("btw-discard", b1_art, b1_tr, self.workspace, initial_num_steps=11), plugin_root=REPO_ROOT, data_dir=self.data_dir)

        # Main M advances to step 12 and opens a second /btw B2 at step 14
        write_transcript(m_tr, build_linear_steps(7, start_step=0))  # ends at step 12
        process_hook(self._payload("main-clean", m_art, m_tr, self.workspace, initial_num_steps=13), plugin_root=REPO_ROOT, data_dir=self.data_dir)
        self.assertNotIn("Dead-End-Experiment", m_ledger.read_text(encoding="utf-8"))

        b2_art, b2_tr = self._conv_dirs("btw-next")
        write_transcript(b2_tr, build_linear_steps(1, start_step=14))
        res_b2 = process_hook(self._payload("btw-next", b2_art, b2_tr, self.workspace, initial_num_steps=15), plugin_root=REPO_ROOT, data_dir=self.data_dir)
        msg_b2 = self._assert_valid_injection(res_b2)
        self.assertIn("Spec-Main: JSON v3", msg_b2)
        self.assertNotIn("Dead-End-Experiment", msg_b2)

    def test_18_promoted_btw_becomes_parent_for_later_forks(self) -> None:
        m_art, m_tr = self._conv_dirs("main-old")
        atomic_write_text(m_art / "memory_ledger.md", DEFAULT_LEDGER_TEMPLATE + "\n- Old-Main\n")
        write_transcript(m_tr, build_linear_steps(4, start_step=512))  # ends at 518
        process_hook(self._payload("main-old", m_art, m_tr, self.workspace, initial_num_steps=519), plugin_root=REPO_ROOT, data_dir=self.data_dir)

        # B1 forks at 520, gets promoted, and advances far past M to step 650
        b1_art, b1_tr = self._conv_dirs("btw-promoted")
        write_transcript(b1_tr, build_linear_steps(1, start_step=520))
        process_hook(self._payload("btw-promoted", b1_art, b1_tr, self.workspace, initial_num_steps=521), plugin_root=REPO_ROOT, data_dir=self.data_dir)
        b1_ledger = b1_art / "memory_ledger.md"
        atomic_write_text(b1_ledger, DEFAULT_LEDGER_TEMPLATE + "\n- Promoted-Spec: Release v2\n")
        b1_steps = build_linear_steps(5, start_step=520)
        b1_steps[-1]["step_index"] = 650
        write_transcript(b1_tr, b1_steps)
        process_hook(self._payload("btw-promoted", b1_art, b1_tr, self.workspace, initial_num_steps=651), plugin_root=REPO_ROOT, data_dir=self.data_dir)

        # Later /btw B3 opens from promoted B1 at step 652
        b3_art, b3_tr = self._conv_dirs("btw-grandchild")
        write_transcript(b3_tr, build_linear_steps(1, start_step=652))
        res_b3 = process_hook(self._payload("btw-grandchild", b3_art, b3_tr, self.workspace, initial_num_steps=653), plugin_root=REPO_ROOT, data_dir=self.data_dir)
        msg_b3 = self._assert_valid_injection(res_b3)
        self.assertIn("Promoted-Spec: Release v2", msg_b3)
        self.assertNotIn("Old-Main", msg_b3)

    def test_19_multi_main_conversations_prefers_step_adjacent_parent(self) -> None:
        m1_art, m1_tr = self._conv_dirs("main-m1")
        atomic_write_text(m1_art / "memory_ledger.md", DEFAULT_LEDGER_TEMPLATE + "\n- M1-Spec\n")
        m1_steps = build_linear_steps(3, start_step=0)
        m1_steps[-1]["step_index"] = 518
        write_transcript(m1_tr, m1_steps)
        process_hook(self._payload("main-m1", m1_art, m1_tr, self.workspace, initial_num_steps=519), plugin_root=REPO_ROOT, data_dir=self.data_dir)

        time.sleep(0.02)
        m2_art, m2_tr = self._conv_dirs("main-m2")
        atomic_write_text(m2_art / "memory_ledger.md", DEFAULT_LEDGER_TEMPLATE + "\n- M2-Spec\n")
        m2_steps = build_linear_steps(3, start_step=0)
        m2_steps[-1]["step_index"] = 800
        write_transcript(m2_tr, m2_steps)
        process_hook(self._payload("main-m2", m2_art, m2_tr, self.workspace, initial_num_steps=801), plugin_root=REPO_ROOT, data_dir=self.data_dir)

        # /btw opens at step 520 -> should match M1 (distance 2), NOT newer M2 (distance 280)
        b_art, b_tr = self._conv_dirs("btw-adj")
        write_transcript(b_tr, build_linear_steps(1, start_step=520))
        res_b = process_hook(self._payload("btw-adj", b_art, b_tr, self.workspace, initial_num_steps=521), plugin_root=REPO_ROOT, data_dir=self.data_dir)
        msg_b = self._assert_valid_injection(res_b)
        self.assertIn("M1-Spec", msg_b)
        self.assertNotIn("M2-Spec", msg_b)

    def test_20_blank_template_not_inherited_and_not_marked_has_ledger(self) -> None:
        self._set_user_config({"activation_mode": "eager"})
        m_art, m_tr = self._conv_dirs("main-blank")
        write_transcript(m_tr, build_linear_steps(2, start_step=0))
        process_hook(self._payload("main-blank", m_art, m_tr, self.workspace, initial_num_steps=3), plugin_root=REPO_ROOT, data_dir=self.data_dir)
        reg = load_registry(self.data_dir)
        m_entry = next(c for c in reg["conversations"] if c["conversationId"] == "main-blank")
        self.assertFalse(m_entry["hasLedger"])
        self.assertEqual(m_entry["ledgerPath"], "")

        b_art, b_tr = self._conv_dirs("btw-from-blank")
        write_transcript(b_tr, build_linear_steps(1, start_step=10))
        res_b = process_hook(self._payload("btw-from-blank", b_art, b_tr, self.workspace, initial_num_steps=11), plugin_root=REPO_ROOT, data_dir=self.data_dir)
        msg_b = self._assert_valid_injection(res_b)
        self.assertNotIn("triggers=inherited", msg_b)
        self.assertIn("triggers=initialized,changed", msg_b)

    def test_21_btw_project_pinned_mode_injects_readonly_warning(self) -> None:
        pinned = self.workspace / ".agents" / "context-anchor" / "memory_ledger.md"
        pinned.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(pinned, DEFAULT_LEDGER_TEMPLATE + "\n- Shared-Project-Rule\n")

        b_art, b_tr = self._conv_dirs("btw-pinned")
        write_transcript(b_tr, build_linear_steps(1, start_step=40))
        res = process_hook(self._payload("btw-pinned", b_art, b_tr, self.workspace, initial_num_steps=42), plugin_root=REPO_ROOT, data_dir=self.data_dir)
        msg = self._assert_valid_injection(res)
        self.assertIn("mode=project", msg)
        self.assertIn("read-only context", msg)
        self.assertIn("Do NOT write exploratory /btw discussion", msg)

    def test_22_chinese_fair_char_and_byte_budget(self) -> None:
        art, tr = self._conv_dirs("conv-cn-budget")
        ledger = art / "memory_ledger.md"
        # Multibyte text within both the character and UTF-8 byte budgets.
        cn_block = "\n".join(f"- 第{i}条设计约束：采用统一接口字段命名与错误码规范，保持最新基线配置。" for i in range(1, 70))
        atomic_write_text(ledger, DEFAULT_LEDGER_TEMPLATE + "\n" + cn_block + "\n")
        write_transcript(tr, build_linear_steps(1))
        res_ok = process_hook(self._payload("conv-cn-budget", art, tr, self.workspace), plugin_root=REPO_ROOT, data_dir=self.data_dir)
        msg_ok = self._assert_valid_injection(res_ok)
        self.assertNotIn("WARNING: Ledger exceeds limit", msg_ok)

        # Exceed max_chars (>5500 chars) -> triggers warning with L2 offload advice
        huge_block = "\n".join(f"- 第{i}条超长明细：" + ("配置参数" * 18) for i in range(1, 65))
        atomic_write_text(ledger, DEFAULT_LEDGER_TEMPLATE + "\n" + huge_block + "\n")
        res_warn = process_hook(self._payload("conv-cn-budget", art, tr, self.workspace, invocation_num=1), plugin_root=REPO_ROOT, data_dir=self.data_dir)
        msg_warn = self._assert_valid_injection(res_warn)
        self.assertIn("WARNING: Ledger exceeds limit", msg_warn)
        self.assertIn("memories/*.md", msg_warn)

    def test_23_l2_memory_save_sync_list_delete_cli(self) -> None:
        art, _ = self._conv_dirs("conv-l2-cli")
        ledger = art / "memory_ledger.md"
        self.assertEqual(ledger_main(["init", "--target", str(ledger)]), 0)

        atomic_write_text(ledger, DEFAULT_LEDGER_TEMPLATE + "\n- API release accepted.\n")
        self.assertEqual(
            ledger_main(
                [
                    "memory-save",
                    "--target",
                    str(ledger),
                    "--name",
                    "api_contract",
                    "--title",
                    "核心接口与字段规范",
                    "--trigger",
                    "修改后端接口或字段定义前必读",
                    "--keywords",
                    "接口,字段,错误码,分页",
                    "--summary",
                    "统一管理全部核心API字段与错误码约定",
                    "--updated",
                    "2026-11-26",
                    "--body",
                    "# 接口规范\n- 分页字段：items / total / next_cursor\n- 错误码前缀：AUTH_ / SYNC_",
                ]
            ),
            0,
        )
        card = art / "memories" / "api_contract.md"
        self.assertTrue(card.is_file())
        ledger_text = ledger.read_text(encoding="utf-8")
        self.assertIn("l2-index:start", ledger_text)
        self.assertIn("`memories/api_contract.md`", ledger_text)
        self.assertIn("统一管理全部核心API字段与错误码约定", ledger_text)
        self.assertEqual(ledger_main(["check", "--target", str(ledger)]), 0)
        self.assertEqual(ledger_main(["memory-list", "--target", str(ledger)]), 0)

        # Delete removes file and cleanly strips the L2 index block when empty
        self.assertEqual(ledger_main(["memory-delete", "--target", str(ledger), "--name", "api_contract"]), 0)
        self.assertFalse(card.exists())
        cleaned_text = ledger.read_text(encoding="utf-8")
        self.assertNotIn("l2-index:start", cleaned_text)
        self.assertEqual(ledger_main(["check", "--target", str(ledger)]), 0)

    def test_24_l2_keyword_hint_fires_on_unchanged_turn_and_dedups(self) -> None:
        art, tr = self._conv_dirs("conv-l2-hint")
        ledger = art / "memory_ledger.md"
        atomic_write_text(ledger, DEFAULT_LEDGER_TEMPLATE + "\n- Active project: Service v12\n")
        self.assertEqual(
            ledger_main(
                [
                    "memory-save",
                    "--target",
                    str(ledger),
                    "--name",
                    "api_contract",
                    "--title",
                    "接口字段规范",
                    "--trigger",
                    "修改接口或错误码前必读",
                    "--keywords",
                    "接口,错误码,API",
                    "--summary",
                    "核心接口约定清单",
                    "--body",
                    "- status: ok",
                ]
            ),
            0,
        )

        # Turn 1: L1 changed (unrelated prompt) -> L1 injected without l2_hint
        write_transcript(tr, build_linear_steps(1))
        res1 = process_hook(
            self._payload("conv-l2-hint", art, tr, self.workspace, last_user_input="capital budget overview"),
            plugin_root=REPO_ROOT,
            data_dir=self.data_dir,
        )
        msg1 = self._assert_valid_injection(res1)
        self.assertNotIn("l2_hint", msg1, "ASCII keyword 'API' must not match substring inside 'capital'")

        # Turn 2: L1 unchanged, Chinese keyword matches -> compact l2_hint fires WITHOUT repeating full L1
        write_transcript(tr, build_linear_steps(2))
        res2_a = process_hook(
            self._payload("conv-l2-hint", art, tr, self.workspace, invocation_num=0, last_user_input="帮我核对登录模块的错误码"),
            plugin_root=REPO_ROOT,
            data_dir=self.data_dir,
        )
        msg2_a = self._assert_valid_injection(res2_a)
        self.assertIn("triggers=l2_hint", msg2_a)
        self.assertIn("`memories/api_contract.md`", msg2_a)
        self.assertIn("Matched: 错误码", msg2_a)
        self.assertNotIn("## 1. Goal & Scope", msg2_a, "Hint-only injection must not duplicate full L1 ledger")

        # Turn 2 second invocation (same turn & prompt) -> deduplicated to silent {}
        res2_b = process_hook(
            self._payload("conv-l2-hint", art, tr, self.workspace, invocation_num=1, last_user_input="帮我核对登录模块的错误码"),
            plugin_root=REPO_ROOT,
            data_dir=self.data_dir,
        )
        self.assertEqual(res2_b, {})

        # Turn 3: ASCII word-boundary keyword 'API' matches -> fires again on new turn
        write_transcript(tr, build_linear_steps(3))
        res3 = process_hook(
            self._payload("conv-l2-hint", art, tr, self.workspace, last_user_input="Update the API contract"),
            plugin_root=REPO_ROOT,
            data_dir=self.data_dir,
        )
        msg3 = self._assert_valid_injection(res3)
        self.assertIn("triggers=l2_hint", msg3)
        self.assertIn("Matched: API", msg3)

    def test_25_l2_hint_merges_with_l1_and_renders_live_index(self) -> None:
        art, tr = self._conv_dirs("conv-l2-unsynced")
        ledger = art / "memory_ledger.md"
        atomic_write_text(ledger, DEFAULT_LEDGER_TEMPLATE + "\n- Architecture Spec v8\n")
        # Hand-create an L2 file WITHOUT calling sync-index
        mem_dir = art / "memories"
        mem_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            mem_dir / "symbols.md",
            "---\ntitle: 命名与术语表\ntrigger: 修改配置项前必读\nkeywords: [配置项, 术语]\nsummary: 全项目统一命名规范\n---\n- TTL: 缓存过期时间\n",
        )

        write_transcript(tr, build_linear_steps(1))
        res = process_hook(
            self._payload("conv-l2-unsynced", art, tr, self.workspace, last_user_input="统一模块配置项里的术语"),
            plugin_root=REPO_ROOT,
            data_dir=self.data_dir,
        )
        msg = self._assert_valid_injection(res)
        self.assertIn("triggers=changed,l2_hint", msg)
        self.assertIn("Session L2 Index", msg)
        self.assertIn("`memories/symbols.md`", msg)
        # check should warn because L2 index is out of sync
        self.assertEqual(ledger_main(["check", "--target", str(ledger)]), 1)
        # sync-index fixes it
        self.assertEqual(ledger_main(["sync-index", "--target", str(ledger)]), 0)
        self.assertEqual(ledger_main(["check", "--target", str(ledger)]), 0)

    def test_26_btw_fork_copies_and_isolates_l2_memories(self) -> None:
        p_art, p_tr = self._conv_dirs("parent-l2")
        p_ledger = p_art / "memory_ledger.md"
        atomic_write_text(p_ledger, DEFAULT_LEDGER_TEMPLATE + "\n- Parent Release v5\n")
        self.assertEqual(
            ledger_main(
                [
                    "memory-save",
                    "--target",
                    str(p_ledger),
                    "--name",
                    "routing_rules",
                    "--title",
                    "当前路由规则",
                    "--trigger",
                    "修改网关路由规则前必读",
                    "--keywords",
                    "路由规则,网关",
                    "--summary",
                    "v5 最新路由与限流策略",
                    "--body",
                    "- 规则1：默认限流 100 req/s",
                ]
            ),
            0,
        )
        write_transcript(p_tr, build_linear_steps(5))
        process_hook(
            self._payload("parent-l2", p_art, p_tr, self.workspace, initial_num_steps=9),
            plugin_root=REPO_ROOT,
            data_dir=self.data_dir,
        )

        # Fork child /btw
        c_art, c_tr = self._conv_dirs("child-l2")
        write_transcript(c_tr, build_linear_steps(1, start_step=20))
        res_c = process_hook(
            self._payload("child-l2", c_art, c_tr, self.workspace, initial_num_steps=22, last_user_input="检查网关路由规则"),
            plugin_root=REPO_ROOT,
            data_dir=self.data_dir,
        )
        child_card = c_art / "memories" / "routing_rules.md"
        parent_card = p_art / "memories" / "routing_rules.md"
        self.assertTrue(child_card.is_file(), "Forked /btw branch must inherit L2 memories/*.md")
        msg_c = self._assert_valid_injection(res_c)
        self.assertIn("triggers=inherited,changed,l2_hint", msg_c)
        self.assertIn(str(child_card), msg_c)

        # Mutate child's L2 card -> parent's L2 card remains untouched
        atomic_write_text(child_card, child_card.read_text(encoding="utf-8") + "\n- 分支实验方案\n")
        self.assertNotIn("分支实验方案", parent_card.read_text(encoding="utf-8"))

    @staticmethod
    def _delay_removal(target):
        # Simulate two delayed directory removals even on non-Windows hosts.
        rmdir = os.rmdir
        delayed = []

        def remove(path, *args, **kwargs):
            if len(delayed) < 2 and target(Path(path)):
                delayed.append(Path(path))
                error = OSError("directory still busy")
                error.winerror = 145
                raise error
            return rmdir(path, *args, **kwargs)

        return patch("os.rmdir", side_effect=remove), delayed

    def test_27_pin_and_unpin_preserve_l2_memories(self) -> None:
        art, _ = self._conv_dirs("conv-pin-l2")
        session_ledger = art / "memory_ledger.md"
        self.assertEqual(ledger_main(["init", "--target", str(session_ledger)]), 0)
        self.assertEqual(
            ledger_main(
                [
                    "memory-save",
                    "--target",
                    str(session_ledger),
                    "--name",
                    "terms",
                    "--title",
                    "术语表",
                    "--keywords",
                    "术语",
                    "--summary",
                    "项目统一术语",
                    "--body",
                    "- 幂等 = idempotent",
                ]
            ),
            0,
        )

        self.assertEqual(
            ledger_main(["pin", "--workspace", str(self.workspace), "--session-ledger", str(session_ledger)]),
            0,
        )
        pinned_card = self.workspace / ".agents" / "context-anchor" / "memories" / "terms.md"
        self.assertTrue(pinned_card.is_file())

        # Update pinned L2 card, then unpin back to a fresh session dir
        atomic_write_text(pinned_card, pinned_card.read_text(encoding="utf-8") + "\n- 重试 = retry\n")
        art2, _ = self._conv_dirs("conv-unpin-dst")
        dst_ledger = art2 / "memory_ledger.md"
        delay, delayed = self._delay_removal(lambda path: path == pinned_card.parent)
        with delay:
            self.assertEqual(
                ledger_main(["unpin", "--workspace", str(self.workspace), "--session-ledger", str(dst_ledger)]),
                0,
            )
        self.assertEqual(delayed, [pinned_card.parent] * 2)
        self.assertFalse(pinned_card.parent.exists())
        self.assertFalse(pinned_card.exists())
        restored_card = art2 / "memories" / "terms.md"
        self.assertTrue(restored_card.is_file())
        self.assertIn("重试 = retry", restored_card.read_text(encoding="utf-8"))

    def test_28_l2_frontmatter_fallbacks_and_max_entries_cap(self) -> None:
        art, _ = self._conv_dirs("conv-l2-edge")
        ledger = art / "memory_ledger.md"
        self.assertEqual(ledger_main(["init", "--target", str(ledger)]), 0)
        mem_dir = art / "memories"
        mem_dir.mkdir(parents=True, exist_ok=True)
        # Hand-written file with no frontmatter + pipe character in heading
        atomic_write_text(mem_dir / "01_plain.md", "# 规则 A | 规则 B\n正文第一行摘要内容\n")
        # Multiline YAML keyword list
        atomic_write_text(
            mem_dir / "02_yaml_list.md",
            "---\ntitle: 多行列表卡\ntrigger: 检查 | 复核\nkeywords:\n  - 复核\n  - 校对\nsummary: 测试多行关键词\n---\n内容\n",
        )
        atomic_write_text(mem_dir / "03_extra.md", "---\ntitle: 第三张\nsummary: 超限截断测试\n---\n内容\n")

        self.assertEqual(ledger_main(["sync-index", "--target", str(ledger), "--max-entries", "2"]), 0)
        text = ledger.read_text(encoding="utf-8")
        self.assertIn(r"规则 A \| 规则 B", text)
        self.assertIn("Showing 2/3 L2 memory cards", text)

    def test_29_l2_keyword_hints_respect_disable_config(self) -> None:
        self._set_user_config({"l2_keyword_hints": False})
        art, tr = self._conv_dirs("conv-l2-off")
        ledger = art / "memory_ledger.md"
        atomic_write_text(ledger, DEFAULT_LEDGER_TEMPLATE + "\n- Spec: v1\n")
        self.assertEqual(
            ledger_main(
                [
                    "memory-save",
                    "--target",
                    str(ledger),
                    "--name",
                    "glossary",
                    "--title",
                    "术语表",
                    "--keywords",
                    "术语,符号",
                    "--summary",
                    "术语",
                    "--body",
                    "- A=1",
                ]
            ),
            0,
        )
        write_transcript(tr, build_linear_steps(1))
        res1 = process_hook(
            self._payload("conv-l2-off", art, tr, self.workspace, last_user_input="核对术语"),
            plugin_root=REPO_ROOT,
            data_dir=self.data_dir,
        )
        msg1 = self._assert_valid_injection(res1)
        self.assertNotIn("l2_hint", msg1)

        write_transcript(tr, build_linear_steps(2))
        res2 = process_hook(
            self._payload("conv-l2-off", art, tr, self.workspace, last_user_input="再核对一次符号"),
            plugin_root=REPO_ROOT,
            data_dir=self.data_dir,
        )
        self.assertEqual(res2, {})


    def _cli(self, *args, code=0):
        out = io.StringIO()
        with redirect_stdout(out):
            result = ledger_main([str(arg) for arg in args])
        self.assertEqual(result, code, out.getvalue())
        return json.loads(out.getvalue())

    def _session(self, name, turns=1, prompt="continue", body=None, workspace=None):
        art, tr = self._conv_dirs(name)
        steps = build_linear_steps(turns)
        steps[-1]["content"] = prompt
        write_transcript(tr, steps)
        ledger = art / "memory_ledger.md"
        if body is not None:
            atomic_write_text(ledger, body)
        payload = self._payload(name, art, tr, workspace or self.workspace, last_user_input=prompt)
        return payload, ledger, tr

    def _post(self, payload, path, **fields):
        call = {"name": "edit_file", "args": {"TargetFile": str(path)}}
        self.assertEqual(post_hook(dict(payload, toolCall=call, **fields)), {})

    def _stop(self, payload, **fields):
        event = dict(payload, fullyIdle=True, terminationReason="NO_TOOL_CALL")
        event.update(fields)
        return stop_hook(event)

    def test_workspace_continuity_and_scope_isolation(self):
        self._set_user_config({"activation_mode": "eager"})
        a, ledger_a, _ = self._session("session-a", body="Private baseline A")
        process_hook(a)
        path = Path(self._cli("workspace-path", "--workspace", self.workspace)["workspace_memories_dir"])
        meta = json.loads((path.parent / "workspace.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["workspaceKey"], common.normalize_workspace_key([str(self.workspace)]))
        self.assertTrue(meta["updatedAt"])
        card = path / "api.md"
        atomic_write_text(card, "---\ntype: feedback\nkeywords: [API]\ntrigger: Before a release\n"
                                "summary: Include a compatibility check\n---\n# Release policy\n")
        self._post(a, card)
        b, ledger_b, _ = self._session("session-b", prompt="Review the API")
        message = self._assert_valid_injection(process_hook(b))
        for value in ("Workspace Shared Memory Index", "scope=workspace", "feedback", "Before a release",
                      "Include a compatibility check", "l2_hint", str(card), "read_file", str(path)):
            self.assertIn(value, message)
        self.assertNotIn("Private baseline A", message)
        self.assertEqual(ledger_a.read_text(encoding="utf-8"), "Private baseline A")
        self.assertTrue(is_template_only(ledger_b.read_text(encoding="utf-8")))
        other = self.root / "other" / self.workspace.name
        other.mkdir(parents=True)
        c, _, _ = self._session("session-c", prompt="Review the API", workspace=other)
        message = self._assert_valid_injection(process_hook(c))
        self.assertNotIn("Workspace Shared Memory Index", message)
        self.assertNotIn(str(card), message)
        self.assertNotIn("l2_hint", message)
        self.assertFalse((self.workspace / ".agents").exists())

    def test_workspace_cli_promote_and_direct_refresh(self):
        payload, ledger, _ = self._session("direct")
        process_hook(payload)
        save = self._cli("memory-save", "--target", ledger, "--name", "client", "--title", "API client",
                         "--keywords", "x,API,梁", "--trigger", "Before release", "--body", "# Client\nUse retries.")
        self.assertEqual(save["ignored_keywords"], ["x"])
        promoted = self._cli("promote", "--workspace", self.workspace, "--source", save["memory_path"],
                             "--name", "retries", "--type", "project")
        dest = Path(promoted["memory_path"])
        parsed = common.parse_memory_card(dest, include_body=True)
        self.assertEqual(parsed["type"], "project")
        self.assertEqual(parsed["title"], "API client")
        self.assertEqual(parsed["keywords"], ["API", "梁"])
        self.assertEqual(parsed["body"].strip(), "# Client\nUse retries.")
        self.assertTrue(Path(save["memory_path"]).exists())
        self.assertIn(str(dest), self._assert_valid_injection(process_hook(payload)))
        atomic_write_text(dest, "# Remote retries\nExponential delay.")
        msg = self._assert_valid_injection(process_hook(payload))
        self.assertIn("Exponential delay.", msg)
        self.assertNotIn("## 1. Goal", msg)
        self._cli("memory-save", "--workspace", self.workspace, "--scope", "workspace", "--name", "style",
                  "--type", "user", "--body", "Use short release notes.")
        self.assertEqual(self._cli("memory-list", "--workspace", self.workspace, "--type", "user")["l2_count"], 1)
        self.assertEqual(self._cli("status", "--workspace", self.workspace)["workspace_l2_count"], 2)
        for slug in ("retries", "style"):
            self._cli("memory-delete", "--workspace", self.workspace, "--name", slug)
        self.assertIn("No workspace memory cards remain", self._assert_valid_injection(process_hook(payload)))

    def test_direct_session_rename_delete_and_stale_empty_index(self):
        payload, ledger, _ = self._session("direct-session", body=DEFAULT_LEDGER_TEMPLATE + "\n- Release v2\n")
        process_hook(payload)
        card = ledger.parent / "memories" / "client.md"
        atomic_write_text(card, "# Client\nClient summary\n")
        self.assertIn("Session L2 Index", self._assert_valid_injection(process_hook(payload)))
        self._cli("sync-index", "--target", ledger)
        process_hook(payload)
        renamed = card.with_name("server.md")
        card.rename(renamed)
        message = self._assert_valid_injection(process_hook(payload))
        self.assertIn("server.md", message)
        self.assertNotIn("client.md", message)
        renamed.unlink()
        self.assertNotIn("client.md", self._assert_valid_injection(process_hook(payload)))
        result = self._cli("check", "--target", ledger, code=1)
        self.assertFalse(result["l2_index_in_sync"])
        self.assertEqual(result["l2_count"], 0)
        self._cli("sync-index", "--target", ledger)
        self.assertTrue(self._cli("check", "--target", ledger)["l2_index_in_sync"])
        self.assertNotIn(common.L2_INDEX_START, ledger.read_text(encoding="utf-8"))

    def test_template_versions_inline_and_missing_sections(self):
        for markers in (common.TEMPLATE_PLACEHOLDER_MARKERS, common.V03_PLACEHOLDERS,
                        common.LEGACY_TEMPLATE_PLACEHOLDER_MARKERS):
            template = "# Memory Ledger\n" + "\n".join("- " + m for m in markers)
            self.assertTrue(is_template_only(template))
            self.assertFalse(is_template_only(template + " Release gated on CI."))
        self.assertTrue(is_template_only("<!-- multi\nline -->\n# Heading"))
        self.assertFalse(is_template_only("<!-- note --> current decision"))
        _, ledger, _ = self._session("template", body=DEFAULT_LEDGER_TEMPLATE)
        self.assertTrue(self._cli("check", "--target", ledger, code=1)["template_only"])
        old = DEFAULT_LEDGER_TEMPLATE.replace("## 3. Task Progress", "## Prior work")
        atomic_write_text(ledger, old + "\n- Verify the task progress.\n")
        result = self._cli("check", "--target", ledger, code=1)
        self.assertFalse(result["template_only"])
        self.assertEqual(result["missing_sections"], ["task progress"])

    def test_independent_index_body_card_and_injection_budgets(self):
        self._set_user_config({"max_chars": 1000, "max_index_chars": 650, "max_injection_chars": 1200,
                               "l2_index_max_entries": 2, "workspace_index_max_entries": 3,
                               "l2_card_max_lines": 10, "l2_card_max_chars": 500})
        body = DEFAULT_LEDGER_TEMPLATE + "\n- Verified build.\n"
        payload, ledger, _ = self._session("budgets", body=body)
        ws = Path(self._cli("workspace-path", "--workspace", self.workspace)["workspace_memories_dir"])
        for directory in (ws, ledger.parent / "memories"):
            for i in range(8):
                atomic_write_text(directory / f"card-{i}.md", f"# Card {i}\n" + ("line\n" * 12 if i == 0 else "text"))
        self._cli("sync-index", "--target", ledger)
        result = self._cli("check", "--target", ledger, code=1)
        self.assertEqual(result["chars"], len(body))
        self.assertTrue(result["l2_index_in_sync"])
        self.assertEqual(result["oversize_l2_cards"], [str(ledger.parent / "memories" / "card-0.md")])
        message = self._assert_valid_injection(process_hook(payload))
        self.assertNotIn("WARNING: Ledger exceeds limit", message)
        self.assertIn("exceeds max_injection_chars", message)
        self.assertLessEqual(len(message), 1200)
        self.assertIn("Verified build.", message)
        for directory, scope, limit in ((ws, "workspace", 3), (ledger.parent / "memories", "session", 2)):
            table, n = common.render_live_index(common.scan_memories_dir(directory), scope, limit, 650)
            self.assertIn(f"Showing {n}/8", table)
            self.assertLessEqual(len(table), 650)
            self.assertIn(f"Showing {n}/8", table)
            self.assertLessEqual(n, limit)
        atomic_write_text(ledger.parent / "memories" / "card-0.md", "x" * 501)
        self.assertEqual(len(self._cli("check", "--target", ledger, code=1)["oversize_l2_cards"]), 1)

    def test_same_turn_three_l1_writes_both_provenance_paths(self):
        for tracked in (True, False):
            with self.subTest(post_tool_use=tracked):
                payload, ledger, tr = self._session(f"writes-{tracked}")
                process_hook(payload)
                steps = build_linear_steps(1)
                for i in range(3):
                    atomic_write_text(ledger, f"# Build\nRelease {i}")
                    steps.extend([{"step_index": 2 * i + 1, "type": "PLANNER_RESPONSE", "tool_calls": [
                        {"name": "edit_file", "args": {"Path": str(ledger)}}]},
                        {"step_index": 2 * i + 2, "type": "GENERIC", "status": "DONE"}])
                    write_transcript(tr, steps)
                    if tracked:
                        self._post(payload, ledger)
                    self.assertEqual(process_hook(dict(payload, invocationNum=i + 1)), {})
                self.assertEqual(self._stop(payload), {})
                steps.append({"type": "CHECKPOINT", "step_index": 7})
                write_transcript(tr, steps)
                msg = self._assert_valid_injection(process_hook(dict(payload, invocationNum=4)))
                self.assertIn("triggers=compacted", msg)
                self.assertIn("Release 2", msg)
                steps.append({"type": "USER_INPUT", "step_index": 8, "content": "continue"})
                write_transcript(tr, steps)
                atomic_write_text(ledger, "External edit")
                self.assertIn("triggers=changed", self._assert_valid_injection(process_hook(payload)))

    def test_l2_post_write_suppresses_echo_but_allows_new_hint(self):
        payload, ledger, _ = self._session("l2-write", prompt="API")
        process_hook(payload)
        first = ledger.parent / "memories" / "retry.md"
        ws = Path(self._cli("workspace-path", "--workspace", self.workspace)["workspace_memories_dir"])
        for card in (first, ws / first.name):
            atomic_write_text(card, "---\nkeywords: [API]\n---\nDetails")
            self._post(payload, card)
            message = self._assert_valid_injection(process_hook(dict(payload, invocationNum=1)))
            self.assertIn("triggers=l2_hint", message)
            self.assertIn(str(card), message)
            self.assertNotIn("# Memory Ledger", message)
            self.assertEqual(process_hook(dict(payload, invocationNum=2)), {})
        self.assertEqual(self._stop(payload), {})
        state = common.load_state(self.data_dir, "l2-write")
        self.assertEqual(state["last_l2_self_write_turn"], 1)

    def test_template_review_turns_4_and_8_without_repeated_nudges(self):
        self._set_user_config({"activation_mode": "eager"})
        payload, _, tr = self._session("four-turn")
        for turn in range(1, 10):
            write_transcript(tr, build_linear_steps(turn))
            result = process_hook(payload)
            if turn == 1:
                self._assert_valid_injection(result)
            elif turn in (4, 8):
                msg = self._assert_valid_injection(result)
                for term in ("triggers=reanchor", "4-turn review", "Populate", "task progress"):
                    self.assertIn(term, msg)
            else:
                self.assertEqual(result, {})
            self.assertEqual(process_hook(dict(payload, invocationNum=1)), {})


    def test_stop_compaction_once_then_sync(self):
        self._set_user_config({"activation_mode": "eager"})
        payload, ledger, tr = self._session("compact-stop")
        process_hook(payload)
        steps = build_linear_steps(1, checkpoints_at=[1])
        write_transcript(tr, steps)
        message = self._assert_valid_injection(process_hook(payload))
        self.assertIn("Post-compaction memory sync", message)
        self.assertFalse(common.load_state(self.data_dir, "compact-stop")["ledger_updated_after_checkpoint"])
        self.assertEqual(self._stop(payload)["decision"], "continue")
        self.assertEqual(self._stop(payload), {})
        self._post(payload, ledger)
        self.assertTrue(common.load_state(self.data_dir, "compact-stop")["ledger_updated_after_checkpoint"])
        self.assertEqual(self._stop(payload), {})
        write_transcript(tr, build_linear_steps(2, checkpoints_at=[1]))
        self.assertEqual(self._stop(payload), {})

    def test_stop_periodic_activity_and_edit_thresholds(self):
        self._set_user_config({"activation_mode": "eager"})
        for label, turns, edits, calls, template, expect in (
            ("quiet", 4, 0, 1, False, False), ("tools", 4, 0, 2, False, True),
            ("early", 3, 1, 1, False, False), ("periodic", 4, 1, 0, False, True),
            ("two-edits", 1, 2, 0, False, True), ("blank-one", 1, 1, 0, True, True),
        ):
            with self.subTest(label=label):
                body = DEFAULT_LEDGER_TEMPLATE if template else "# Ledger\nBaseline v4"
                payload, _, tr = self._session(label, turns=turns, body=body)
                process_hook(payload)
                steps = build_linear_steps(turns)
                steps.append({"type": "PLANNER_RESPONSE", "tool_calls": [
                    {"name": "read_file", "args": {"Path": "test.py"}} for _ in range(calls)]})
                write_transcript(tr, steps)
                for n in range(edits):
                    self._post(payload, self.workspace / f"module{n}.py")
                self.assertEqual(self._stop(payload, terminationReason="model_stop").get("decision") == "continue", expect)
                self.assertEqual(self._stop(payload), {})

    def test_stop_guards_fail_open(self):
        payload, ledger, tr = self._session("guard", body=DEFAULT_LEDGER_TEMPLATE)
        process_hook(payload)
        self._post(payload, self.workspace / "source.py")
        for fields in ({"fullyIdle": False}, {"continuationActive": True}, {"executionNum": 2},
                       {"terminationReason": "ERROR"}, {"terminationReason": "USER_CANCELED"},
                       {"terminationReason": "MAX_INVOCATIONS"}, {"conversationId": ""}, {"isSubagent": True}):
            self.assertEqual(self._stop(payload, **fields), {})
        self._set_user_config({"enable_stop_review": False})
        self.assertEqual(self._stop(payload), {})
        self._set_user_config({})
        self._cli("pause", "--target", ledger)
        self.assertEqual(self._stop(payload), {})
        self._cli("resume", "--target", ledger)
        steps = build_linear_steps(1)
        steps.append({"type": "TOOL_CALL", "step_index": 1, "name": "write_file", "args": {"path": str(ledger)}})
        steps.append({"type": "GENERIC", "step_index": 2, "status": "DONE"})
        write_transcript(tr, steps)
        self.assertEqual(self._stop(payload), {})
        write_transcript(tr, build_linear_steps(1))
        self._post(payload, ledger)
        self.assertEqual(self._stop(payload), {})
        ledger.unlink()
        self.assertEqual(self._stop(payload), {})

    def test_stop_read_only_branch_and_concurrent_single_shot(self):
        self._set_user_config({"activation_mode": "eager"})
        payload, _, tr = self._session("stop-fork")
        write_transcript(tr, build_linear_steps(1, start_step=25, checkpoints_at=[1]))
        process_hook(payload)
        self.assertEqual(self._stop(payload), {})
        self._post(payload, self.workspace / "module.py")
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self._stop(payload), range(2)))
        self.assertCountEqual([r.get("decision") for r in results], ["continue", None])

    def test_post_tool_target_aliases_and_exclusions(self):
        payload, ledger, _ = self._session("post-paths", body=DEFAULT_LEDGER_TEMPLATE)
        process_hook(payload)
        for target in (self.root / "outside.py", self.workspace / "scratch" / "debug",
                       self.workspace / ".system_generated" / "logs" / "tool",
                       self.workspace / ".agents" / "context-anchor" / "notes"):
            self._post(payload, target)
        self._post(payload, self.workspace / "failed", error="write failed")
        self._post(payload, self.workspace / "helper", isSubagent=True)
        self.assertFalse(common.load_state(self.data_dir, "post-paths").get("workspace_edits_since_ledger_update"))
        for prop in ("Path", "TargetFile", "AbsolutePath", "path", "file_path"):
            post_hook(dict(payload, toolCall={"name": "write_file", "args": {prop: str(self.workspace / "src.py")}}))
        self.assertEqual(common.load_state(self.data_dir, "post-paths")["workspace_edits_since_ledger_update"], 5)
        self._post(payload, ledger)
        state = common.load_state(self.data_dir, "post-paths")
        self.assertEqual(state["last_workspace_edit_turn"], 1)
        self.assertEqual(state["workspace_edits_since_ledger_update"], 0)

    def test_recall_continuation_ranking_and_checkpoint_fingerprint(self):
        payload, ledger, tr = self._session("recall", prompt="继续按上轮方案")
        goal = DEFAULT_LEDGER_TEMPLATE.replace("- In Progress:", "- In Progress: Parser changes")
        atomic_write_text(ledger, goal)
        steps = [{"type": "USER_INPUT", "content": "Review the API", "step_index": 0},
                 {"type": "USER_INPUT", "content": "继续按上轮方案", "step_index": 2}]
        write_transcript(tr, steps)
        directory = ledger.parent / "memories"
        for slug, keyword in (("history", "API"), ("task", "Parser"), ("current", "继续")):
            atomic_write_text(directory / (slug + ".md"), f"---\nkeywords: [{keyword}]\n---\n# {slug}")
        msg = self._assert_valid_injection(process_hook(payload))
        hints = msg.split("Matched cards for this turn.")[1]
        self.assertLess(hints.index("current.md"), hints.index("history.md"))
        self.assertIn("task.md", hints)
        self.assertEqual(process_hook(payload), {})
        card = directory / "new.md"
        atomic_write_text(card, "---\nkeywords: [API]\n---\n# Added")
        self.assertIn("l2_hint", self._assert_valid_injection(process_hook(payload)))
        atomic_write_text(card, "---\nkeywords: [API]\n---\n# Edited")
        self.assertIn("l2_hint", self._assert_valid_injection(process_hook(payload)))
        self.assertEqual(process_hook(payload), {})
        steps.append({"type": "CHECKPOINT", "step_index": 4})
        write_transcript(tr, steps)
        msg = self._assert_valid_injection(process_hook(payload))
        self.assertIn("compacted,l2_hint", msg)
        self.assertIn("Session L2 Index", msg)
        self.assertEqual(process_hook(payload), {})

    def test_keyword_single_character_and_boundaries(self):
        for keyword, prompt, expected in (("梁", "组件梁", True), ("x", "x", False), ("API", "capital", False),
                                          ("API", "open API.", True), ("API", "API_VERSION", False)):
            self.assertEqual(common._keyword_matches_text(keyword, prompt, prompt.lower()), expected)

    def test_pin_conflict_force_and_unpin_failure_preserves_bundle(self):
        _, ledger, _ = self._session("migrate", body="Release A")
        args = ("--workspace", self.workspace)
        project = Path(self._cli("pin", *args, "--session-ledger", ledger)["path"])
        atomic_write_text(project, "Release B")
        self.assertEqual(self._cli("pin", *args)["status"], "exists")
        self.assertEqual(self._cli("pin", *args, "--session-ledger", ledger, code=1)["status"], "conflict")
        self.assertEqual(project.read_text(encoding="utf-8"), "Release B")
        self._cli("pin", *args, "--session-ledger", ledger, "--force")
        self.assertEqual(project.read_text(encoding="utf-8"), "Release A")
        cards = project.parent / "memories"
        atomic_write_text(cards / "first.md", "First")
        bad = cards / "second.md"
        bad.write_bytes(b"\xff")
        orig = {p: p.read_bytes() for p in (project, cards / "first.md", bad)}
        atomic_write_text(ledger, "Current session")
        restored = self._cli("unpin", *args, "--session-ledger", ledger, code=2)
        self.assertIn(str(bad.resolve()), " ".join(restored["errors"]))
        self.assertEqual({p: p.read_bytes() for p in orig}, orig)
        self.assertEqual(ledger.read_text(encoding="utf-8"), "Current session")
        self.assertFalse((ledger.parent / "memories" / "first.md").exists())
        self._cli("unpin", *args, code=2)
        self.assertEqual({p: p.read_bytes() for p in orig}, orig)

    def test_migration_requires_verified_destinations_and_rolls_back(self):
        _, src, _ = self._session("verify", body="Private")
        args = ("--workspace", self.workspace, "--session-ledger", src)
        project = Path(self._cli("pin", *args)["path"])
        card = project.parent / "memories" / "topic.md"
        atomic_write_text(card, "Pinned topic")
        atomic_write_text(project, "Pinned ledger")
        with patch("ledger_tool.copy_memories_dir", return_value=(1, [])):
            self.assertEqual(self._cli("unpin", *args, code=2)["status"], "error")
        old_card = src.parent / "memories" / "topic.md"
        atomic_write_text(old_card, "Previous session topic")
        replace_file = os.replace
        def fail_activation(source, destination):
            if destination == src:
                raise OSError("simulated publish failure")
            return replace_file(source, destination)
        with patch("ledger_tool.os.replace", side_effect=fail_activation):
            self.assertEqual(self._cli("unpin", *args, code=2)["status"], "error")
        self.assertEqual(old_card.read_text(encoding="utf-8"), "Previous session topic")
        self.assertEqual(src.read_text(encoding="utf-8"), "Private")
        self.assertEqual(project.read_text(encoding="utf-8"), "Pinned ledger")
        self.assertEqual(card.read_text(encoding="utf-8"), "Pinned topic")

    def test_per_conversation_registry_concurrent_updates_and_legacy_pruning(self):
        self._set_user_config({"activation_mode": "eager"})
        legacy = {"conversationId": "legacy", "updatedAt": "2024-01-01T00:00:00Z"}
        common.atomic_write_json(self.data_dir / "registry.json", {"conversations": [legacy]})
        # Independent hook processes exercise real OS locks and atomic rename.
        payloads = [self._session(name)[0] for name in ("alpha", "beta")]
        def run(payload):
            return subprocess.run([sys.executable, str(SCRIPTS_DIR / "pre_invocation.py")],
                                  input=json.dumps(payload).encode(), capture_output=True, check=True)
        with ThreadPoolExecutor(max_workers=2) as pool:
            for proc in pool.map(run, payloads):
                self._assert_valid_injection(json.loads(proc.stdout))
        self.assertEqual({e["conversationId"] for e in load_registry(self.data_dir)["conversations"]},
                         {"legacy", "alpha", "beta"})
        self.assertEqual({p.stem for p in (self.data_dir / "registry").glob("*.json")}, {"alpha", "beta", "legacy"})
        self._set_user_config({"registry_max_entries": 1})
        self.assertEqual(len(load_registry(self.data_dir)["conversations"]), 1)
        self.assertEqual(len(list((self.data_dir / "registry").glob("*.json"))), 1)

    def test_bom_tool_evidence_and_repeated_fallback_prompts(self):
        payload, ledger, tr = self._session("fallback", prompt="继续")
        records = [
            {"type": "USER_INPUT", "content": "1"}, {"type": "USER_INPUT", "content": "2"},
            {"type": "TOOL_CALL", "name": "edit_file", "args": {"path": str(ledger)}},
            {"type": "USER_INPUT", "content": "3"}, {"type": "USER_INPUT", "content": "4"},
            {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "read_file", "args": {"path": str(ledger)}}]},
        ]
        write_transcript(tr, records)
        tr.write_bytes(b"\xef\xbb\xbf" + tr.read_bytes())
        info = common.parse_transcript(tr)
        self.assertEqual(info["recent_user_inputs"], ["2", "3", "4"])
        self.assertEqual(info["user_turns"], 4)
        self.assertFalse(info["current_turn_has_ledger_write"])
        self.assertEqual(info["current_turn_tool_calls"], 1)
        write_transcript(tr, [])
        for n in range(4):
            event = dict(payload, invocationNum=0, initialNumSteps=n * 3)
            process_hook(event)
            self.assertEqual(process_hook(dict(event, invocationNum=1, initialNumSteps=n * 3 + 1)), {})
            self.assertEqual(common.load_state(self.data_dir, "fallback")["fallback_turns"], n + 1)

    def test_explicit_parent_and_ambiguous_or_unreachable_candidates(self):
        key = common.normalize_workspace_key([str(self.workspace)])
        def candidate(name, first, last, timestamp):
            return dict(conversationId=name, firstStepIndex=first, lastStepIndex=last,
                        updatedAt=timestamp, workspaceKey=key, isForked=False)
        old = "2025-01-01T00:00:00+00:00"
        new = "2025-01-02T00:00:00+00:00"
        a, b = candidate("a", 0, 39, old), candidate("b", 0, 41, new)
        def find(items, parent_id=None):
            return common.find_fork_parent({"conversations": items}, "child", key, 41, max_age_hours=0,
                                           current_first_step=40, parent_id=parent_id)
        self.assertIsNone(find([a, b]))
        self.assertIsNone(find([a, dict(a, conversationId="second", updatedAt=new)]))
        self.assertEqual(find([dict(a, updatedAt=new), dict(b, updatedAt=old)])["conversationId"], "a")
        self.assertIsNone(find([candidate("future", 41, 42, new), candidate("unreachable", 0, 800, new)]))
        self.assertEqual(find([a, b], "b")["conversationId"], "b")
        self.assertIsNone(find([a, b], "unknown"))
        parent, _, _ = self._session("explicit", body="Confirmed release v8")
        process_hook(parent)
        child, _, _ = self._session("child")
        msg = self._assert_valid_injection(process_hook(dict(child, parentConversationId="explicit")))
        self.assertIn("Confirmed release v8", msg)
        self.assertIn("inherited", msg)

    def test_resume_whitespace_and_identical_project_scope_switch(self):
        p, ledger, _ = self._session("switch", body="<!--  context-anchor:  paused  -->Active change")
        self.assertEqual(process_hook(p), {})
        self._cli("resume", "--target", ledger)
        self.assertEqual(ledger.read_text(encoding="utf-8"), "Active change")
        process_hook(p)
        project_dir = self.workspace / ".agents" / "context-anchor"
        delay, delayed = self._delay_removal(lambda path: path.parent == project_dir.resolve())
        with delay:
            self._cli("pin", "--workspace", self.workspace, "--session-ledger", ledger)
        self.assertEqual(len(delayed), 2)
        self.assertEqual(delayed[0], delayed[1])
        self.assertFalse(delayed[0].exists())
        self._post(p, self.workspace / ".agents" / "context-anchor" / "memory_ledger.md")
        msg = self._assert_valid_injection(process_hook(dict(p, invocationNum=1)))
        self.assertIn("mode=project | triggers=changed", msg)
        state = common.load_state(self.data_dir, "switch")
        self.assertEqual(state["ledger_mode"], "project")
        self.assertEqual(Path(state["ledger_path"]).parent.parent.name, ".agents")

    def test_three_hook_subprocess_contract(self):
        self._set_user_config({"activation_mode": "eager"})
        p, _, tr = self._session("编码", prompt="继续")
        env = dict(os.environ, PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
        def run(script, payload):
            cmd = ["cmd", "/d", "/c", "python"] if os.name == "nt" else [sys.executable]
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8") if isinstance(payload, dict) else payload
            proc = subprocess.run(cmd + ["./scripts/" + script + ".py"], input=raw, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, env=env, cwd=REPO_ROOT, check=True)
            self.assertEqual(proc.stderr, b"")
            return json.loads(proc.stdout.decode("ascii"))
        for script in ("pre_invocation", "post_tool_use", "stop_hook"):
            for malformed in (b"{", b"[]", b"\xff", b""):
                self.assertEqual(run(script, malformed), {})
        self._assert_valid_injection(run("pre_invocation", p))
        p["toolCall"] = {"name": "write_file", "args": {"AbsolutePath": str(self.workspace / "接口.py")}}
        self.assertEqual(run("post_tool_use", p), {})
        self.assertEqual(common.load_state(self.data_dir, "编码")["workspace_edits_since_ledger_update"], 1)
        p.update(fullyIdle=True, terminationReason="NO_TOOL_CALL")
        self.assertEqual(run("stop_hook", p)["decision"], "continue")
        self.assertEqual(run("stop_hook", p), {})

    def test_long_pure_chat_recovers_corrections_once_without_copying_history_to_cards(self):
        self._set_user_config({"activation_mode": "eager"})
        p, ledger, tr = self._session("long", turns=20, prompt="继续做青色图例")
        steps = [{"type": "USER_INPUT", "step_index": j,
                  "content": f"<USER_REQUEST>闲聊第{j}次</USER_REQUEST>"} for j in range(20)]
        steps[0]["content"] = "为活动配置青色图例"
        steps[2]["content"] = "图例必须放在底部。"
        steps[4]["content"] = "请记住 密码=NEVER_SHOW"
        steps[16]["content"] = "更正，青色图例改为顶部，底部作废。"
        steps[19]["content"] = p["lastUserInput"]
        steps.append({"type": "CHECKPOINT", "step_index": 20})
        write_transcript(tr, steps)
        msg = self._assert_valid_injection(process_hook(p))
        self.assertLess(msg.index("U2 ·"), msg.index("U16 ·"))
        self.assertIn("顶部", msg)
        self.assertNotIn("NEVER_SHOW", msg)
        self.assertEqual(process_hook(dict(p, invocationNum=1)), {})
        self.assertNotIn("图例", ledger.read_text("utf8"))
        self.assertEqual(self._cli("status", "--workspace", self.workspace)["workspace_l2_count"], 0)
        self.assertEqual(self._stop(p)["decision"], "continue")
        self.assertEqual(self._stop(p), {})

    def test_long_request_recovers_middle_correction_from_matching_full_step(self):
        p, ledger, tr = self._session("long-full", turns=2, prompt="继续处理松鼠节图例")
        left, right = "最初提案。" * 180, "补充材料。" * 180
        middle = "更正，松鼠节图例必须位于左下角，取消右侧栏。"
        def entry(index, text):
            return {"step_index": index, "type": "USER_INPUT",
                    "content": "<USER_REQUEST>" + text + "</USER_REQUEST><ADDITIONAL_METADATA>NEVER_SHOW</ADDITIONAL_METADATA>"}
        short = entry(0, left + "\n<truncated 128 bytes>\n" + right)
        current = entry(10, p["lastUserInput"])
        write_transcript(tr, [short, current])
        full = tr.with_name("transcript_full.jsonl")
        write_transcript(full, [entry(0, left + middle + right), current])
        parsed = common.parse_transcript(tr)
        self.assertIn(middle, parsed["requests"][0][1])
        self.assertIn(middle, parsed["recent_user_inputs"][0])
        message = self._assert_valid_injection(process_hook(p))
        self.assertIn(middle, message)
        self.assertNotIn("NEVER_SHOW", message)
        self.assertFalse(ledger.exists(), "recall alone must not create a ledger")
        self.assertLess(len(message), 4000)
        write_transcript(full, [entry(0, "unrelated prior turn " + left + middle + right), current])
        self.assertNotIn(middle, common.parse_transcript(tr)["requests"][0][1])
        write_transcript(full, [entry(22, left + middle + right), current])
        self.assertNotIn(middle, common.parse_transcript(tr)["requests"][0][1])

    def test_empty_text_only_turn_four_and_correction_review(self):
        self._set_user_config({"activation_mode": "eager"})
        for name, count, prompt in [("plain", 4, "还有哪些细节"), ("correction", 2, "改为橙色")]:
            p, _, _ = self._session(name, turns=count, prompt=prompt)
            process_hook(p)
            self.assertEqual(self._stop(p)["decision"], "continue")
            self.assertEqual(self._stop(p), {})

    def test_read_only_or_strict_answer_does_not_trigger_an_extra_reply(self):
        p, ledger, _ = self._session("read-only-question", prompt="张数只允许整数。先不要写文件，只用两句说明。")
        process_hook(p)
        self.assertFalse(ledger.exists())
        self.assertEqual(self._stop(p), {})
        q, _, _ = self._session("exact-response", turns=4, prompt="参数必须大于零，最后只用一句中文告诉我结果。")
        process_hook(q)
        self.assertEqual(self._stop(q), {})
        r, _, _ = self._session("normal-correction", turns=4, prompt="参数必须大于零，更新后续计划。")
        process_hook(r)
        self.assertEqual(self._stop(r)["decision"], "continue")

    def test_explicit_preference_updates_same_card_and_recalls_body_in_new_chat(self):
        for index, value in enumerate(["冰蓝", "橙红"]):
            p, _, _ = self._session("author" + str(index), prompt=f"记住：封面配色={value}")
            self.assertIn("preference_saved", self._assert_valid_injection(process_hook(p)))
            self.assertEqual(process_hook(dict(p, invocationNum=2)), {})
        status = self._cli("status", "--workspace", self.workspace)
        self.assertEqual(status["workspace_l2_count"], 1)
        index = Path(status["workspace_index"]).read_text("utf8")
        self.assertIn("橙红", index)
        self.assertNotIn("冰蓝", index)
        p, _, _ = self._session("reader", prompt="封面配色怎么用？")
        msg = self._assert_valid_injection(process_hook(p))
        self.assertIn("How to apply:", msg)
        self.assertNotIn("冰蓝", msg)
        for name, prompt in [("secret", "记住：密码=12345678"), ("private", "记住：保密规则=隐私")]:
            p, _, _ = self._session(name, prompt=prompt)
            self.assertNotIn("preference_saved", self._assert_valid_injection(process_hook(p)))
        self.assertEqual(self._cli("status", "--workspace", self.workspace)["workspace_l2_count"], 1)

    def test_readonly_engramory_adaptation_skips_escape_and_unindexed_cards(self):
        self._set_user_config({"read_engramory": True})
        root = self.workspace / ".engramory-memory"
        atomic_write_text(root / "MEMORY.md", "- [labels](labels.md)\n- [oops](../outside.md)\n- [lost](lost.md)")
        atomic_write_text(root / "labels.md", "---\nname: labels\ndescription: 封面字号\n"
                          "type: feedback\n---\n正文证据 17pt")
        atomic_write_text(root / "other.md", "unindexed-information")
        atomic_write_text(self.workspace / "outside.md", "outside-information")
        before = {p: p.read_bytes() for p in root.iterdir()}
        p, _, _ = self._session("port", prompt="封面字号是多少")
        msg = self._assert_valid_injection(process_hook(p))
        self.assertIn("正文证据 17pt", msg)
        self.assertIn("跳过 2", msg)
        self.assertNotIn("outside-information", msg)
        self.assertNotIn("unindexed-information", msg)
        self.assertEqual(before, {p: p.read_bytes() for p in root.iterdir()})

    def test_explicit_cross_chat_recovery_and_ambiguous_topic_isolation(self):
        first, _, _ = self._session("first", prompt="新建", body="青石图标采用灰底")
        process_hook(first)
        p, _, _ = self._session("next", prompt="继续上次的青石图标")
        self.assertIn("青石图标采用灰底", self._assert_valid_injection(process_hook(p)))
        p, _, _ = self._session("sibling", prompt="新建", body="独立包装设计")
        process_hook(p)
        p, _, _ = self._session("ambiguous", prompt="继续上次")
        msg = self._assert_valid_injection(process_hook(p))
        self.assertIn("多个候选", msg)
        self.assertNotIn("独立包装设计", msg)
        self.assertNotIn("青石图标", msg)

    def test_correction_survives_many_strong_older_matches(self):
        from recall import prior_requests
        question = "活动报名开放时间与人数限制"
        requests = [(i, question + "再讨论") for i in range(12)]
        requests.extend([(12, "更正，改成周五"), (13, question)])
        recalled = prior_requests({"requests": requests}, question, True)
        self.assertIn("U12 · 更正，改成周五", recalled)
        self.assertLessEqual(recalled.count(" · "), 4)

    def test_protected_workspace_and_sensitive_cards_keep_content_out_of_injections(self):
        self._set_user_config({"activation_mode": "eager"})
        protected = self.workspace / "保密"
        protected.mkdir()
        p, ledger, _ = self._session("private", body="PRIVATE_MARKER", workspace=protected)
        msg = self._assert_valid_injection(process_hook(p))
        self.assertIn("local-only", msg)
        self.assertNotIn("PRIVATE_MARKER", msg)
        self.assertEqual(self._stop(p), {})
        self._cli("memory-save", "--workspace", protected, "--name", "sample", "--body", "note", code=2)
        atomic_write_text(ledger, "保密资料 PRIVATE_MARKER")
        self._cli("promote", "--workspace", self.workspace, "--source", ledger, "--name", "sample", code=2)
        target = Path(self._cli("workspace-path", "--workspace", self.workspace)["workspace_memories_dir"])
        atomic_write_text(target / "unsafe.md", "---\ntitle: private\n---\n保密资料 PRIVATE_MARKER")
        q, _, _ = self._session("new-reader", prompt="private")
        self.assertNotIn("PRIVATE_MARKER", self._assert_valid_injection(process_hook(q)))
        self.assertNotIn("PRIVATE_MARKER", (target.parent / "MEMORY.md").read_text("utf8"))

    def test_ledger_writes_must_match_the_active_path_and_protect_card_stores(self):
        p, ledger, tr = self._session("guard", prompt="核对主题")
        def check(path, body):
            tool = {"name": "write_file", "args": {"Path": str(path), "Content": body}}
            return guard_memory_write(dict(p, toolCall=tool))["decision"]
        self.assertEqual(check(ledger, DEFAULT_LEDGER_TEMPLATE), "allow")
        self.assertEqual(check(self.workspace / "scratch.txt", DEFAULT_LEDGER_TEMPLATE), "deny")
        self.assertEqual(check(self.workspace / "scratch.txt", "plain text"), "allow")
        self.assertEqual(check(ledger.parent.parent / "another" / ledger.name, "misrouted"), "deny")
        self.assertEqual(check(ledger, "保密原文"), "deny")
        self.assertEqual(check(ledger.parent / "memories/note.md", "保密内容"), "deny")
        self.assertEqual(check(ledger, "confirmed task scope"), "allow")

    def test_guard_write_payload_matrix(self):
        p, ledger, _ = self._session("matrix")
        for tool, fields in (
            ("write_file", lambda text: {"Content": text}),
            ("edit_file", lambda text: {"Edits": [{"Target": "old", "Replacement": text}]}),
            ("multi_replace_file_content", lambda text: {
                "ReplacementChunks": [{"TargetContent": "old", "ReplacementContent": text}]}),
        ):
            for path, text, expected in (
                (ledger, "Release ready", "allow"),
                (ledger, "保密资料", "deny"),
                (self.workspace / "other.md", "# Memory Ledger\n", "deny"),
            ):
                with self.subTest(tool=tool, text=text):
                    call = {"name": tool, "args": {"Path": str(path), **fields(text)}}
                    self.assertEqual(guard_memory_write(dict(p, toolCall=call))["decision"], expected)

    def test_guard_nested_json_checks_every_replacement_and_ignores_removed_text(self):
        p, ledger, _ = self._session("nested")
        card = ledger.parent / "memories" / "review.md"
        for tool, array, key in (
            ("edit_file", "Edits", "Replacement"),
            ("edit_file", "Edits", "replacement"),
            ("multi_replace_file_content", "ReplacementChunks", "ReplacementContent"),
            ("multi_replace_file_content", "ReplacementChunks", "replacementContent"),
            ("multi_replace_file_content", "ReplacementChunks", "Replacement"),
        ):
            for path, text, expected in (
                (ledger, "clean", "allow"),
                (card, "clean", "allow"),
                (card, "密码", "deny"),
                (ledger, '{"secret": "example"}', "deny"),
                (self.workspace / "notes.md", "# Memory Ledger", "deny"),
                (self.workspace / "notes.md", "<!-- context-anchor: overwrite-in-place -->", "deny"),
            ):
                with self.subTest(array=array, key=key, text=text, path=path.name):
                    items = [{key: "first"}, {"Target": "稿件", "TargetContent": "密码", key: json.dumps("\n" + text)}]
                    args = {"TargetFile": json.dumps(str(path)), array: json.dumps(items)}
                    call = {"name": tool, "arguments": json.dumps(args)}
                    self.assertEqual(guard_memory_write(dict(p, toolCall=call))["decision"], expected)

    def test_guard_top_level_fields_and_fallback(self):
        p, ledger, _ = self._session("top-level")
        for field in ("Content", "CodeContent", "ReplacementContent", "new_string", "newString", "Replacement"):
            with self.subTest(field=field):
                args = {"AbsolutePath": str(self.workspace / "notes.md"), "content": "first",
                        "TargetContent": "保密", field: json.dumps("\n# Memory Ledger")}
                call = {"name": "replace_file_content", "args": args}
                self.assertEqual(guard_memory_write(dict(p, toolCall=call))["decision"], "deny")
                args.update(AbsolutePath=str(ledger))
                self.assertEqual(guard_memory_write(dict(p, toolCall=call))["decision"], "allow")
        proc = subprocess.run([sys.executable, "-B", str(SCRIPTS_DIR / "post_tool_use.py"), "--guard"],
                              input=b"{", capture_output=True, check=True)
        self.assertEqual(json.loads(proc.stdout), {"decision": "allow"})

    def test_technical_terms_survive_guard_injection_and_card_recall(self):
        text = "HTTP Cookie policy, password hashing, passwd syntax, API key rotation, token expiry, secret storage"
        p, ledger, _ = self._session("technical", prompt="HTTP", body=text)
        call = {"name": "edit_file", "args": {"Path": str(ledger), "Edits": [{"Replacement": text}]}}
        self.assertEqual(guard_memory_write(dict(p, toolCall=call))["decision"], "allow")
        self._cli("memory-save", "--workspace", self.workspace, "--name", "auth", "--body", text,
                  "--keywords", "HTTP")
        message = self._assert_valid_injection(process_hook(p))
        self.assertIn(text, message)
        self.assertIn("scope=workspace", message)
        self.assertNotIn("账本含敏感内容", message)

    def test_assigned_credentials_and_private_markers_stay_blocked(self):
        p, ledger, _ = self._session("protected-text", body='{"secret": "sample-only"}')
        for text in (
            "password=test", "PASSWD : test", "Cookie: sid=test", "secret = test", "api_key=test",
            "api-key: test", "api key = test", "token:test", '{"cookie":"test"}', '{"token" : "test"}',
            "private key", "sk-" + "x" * 12, "ghp_example", "Bearer sample-only", ".env.local",
            "confidential", "秘密", "保密", ".env",
            "密码", "口令", "密钥", "令牌",
        ):
            with self.subTest(text=text):
                call = {"name": "write_to_file", "args": {"TargetFile": str(ledger), "CodeContent": text}}
                self.assertEqual(guard_memory_write(dict(p, toolCall=call))["decision"], "deny")
        msg = self._assert_valid_injection(process_hook(p))
        self.assertIn("账本含敏感内容", msg)
        self.assertNotIn("sample-only", msg)
        self._cli("memory-save", "--workspace", self.workspace, "--name", "auth", "--body", "secret=test", code=2)

    def test_restricted_directories_and_ancestor_marker_stay_protected(self):
        for folder in ("保密", "秘密", "confidential", "cookie", "password", "api_key"):
            with self.subTest(folder=folder):
                self.assertTrue(common.restricted_workspace(str(self.workspace / folder / "src")))
        root = self.workspace / "sub"
        root.mkdir()
        self.assertFalse(common.restricted_workspace(str(root)))
        atomic_write_text(self.workspace / ".codex-bridge-local-only", "")
        p, ledger, _ = self._session("marked", workspace=root, body="LOCAL_BODY")
        call = {"name": "write_file", "args": {"Path": str(ledger), "Content": "plain"}}
        self.assertEqual(guard_memory_write(dict(p, toolCall=call))["decision"], "deny")
        msg = self._assert_valid_injection(process_hook(p))
        self.assertIn("local-only", msg)
        self.assertNotIn("LOCAL_BODY", msg)
        self._cli("memory-save", "--workspace", root, "--name", "note", "--body", "plain", code=2)

    def test_config_manifest_and_bom_free_outputs(self):
        self.assertEqual(json.loads((REPO_ROOT / "config.default.json").read_bytes()), common.DEFAULT_CONFIG)
        hooks = json.loads((REPO_ROOT / "hooks.json").read_bytes())["context-anchor"]
        self.assertEqual(set(hooks), {"PreInvocation", "PreToolUse", "PostToolUse", "Stop"})
        self.assertEqual(set(hooks["PreToolUse"][0]["matcher"].split("|")), common.WRITE_TOOLS)
        self.assertEqual(hooks["PreToolUse"][0]["hooks"], [
            {"type": "command", "command": "python ./scripts/post_tool_use.py --guard", "timeout": 5}])
        self.assertEqual(set(hooks["PostToolUse"][0]["matcher"].split("|")), common.WRITE_TOOLS)
        for event, script, timeout in (("PreInvocation", "pre_invocation", 10), ("PostToolUse", "post_tool_use", 5),
                                       ("Stop", "stop_hook", 5)):
            group = hooks[event][0]
            self.assertEqual(group.get("hooks", [group]), [
                {"type": "command", "command": f"python ./scripts/{script}.py", "timeout": timeout}])
        payload, ledger, _ = self._session("encoding", body=DEFAULT_LEDGER_TEMPLATE)
        process_hook(payload)
        self._cli("memory-save", "--workspace", self.workspace, "--name", "编码", "--body", "保存进度")
        for path in [ledger, *self.data_dir.rglob("*.md"), *self.data_dir.rglob("*.json")]:
            data = path.read_bytes()
            self.assertFalse(data.startswith(b"\xef\xbb\xbf"))
            self.assertNotIn(b"\r\n", data)
            data.decode("utf-8")


    def test_checkpoint_reinjects_both_scopes_and_new_matches(self):
        p, ledger, tr = self._session("both", prompt="API")
        ws = Path(self._cli("workspace-path", "--workspace", self.workspace)["workspace_memories_dir"])
        cards = [ledger.parent / "memories" / "service.md", ws / "service.md"]
        for card in cards:
            atomic_write_text(card, "---\nkeywords: [API]\n---\n# Service")
        process_hook(p)
        write_transcript(tr, build_linear_steps(1, checkpoints_at=[1]))
        msg = self._assert_valid_injection(process_hook(dict(p, invocationNum=2)))
        for value in ("compacted,l2_hint", "Post-compaction memory sync", "Workspace Shared Memory Index",
                      "Session L2 Index", str(cards[0]), str(cards[1]), "scope=workspace", "scope=session"):
            self.assertIn(value, msg)
        self.assertEqual(process_hook(p), {})

    def test_mixed_write_provenance_and_manual_edit_same_turn(self):
        p, ledger, tr = self._session("mixed-writes")
        process_hook(p)
        steps = build_linear_steps(1)
        call = {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"path": str(ledger)}}]}
        steps.extend([dict(call, step_index=1), {"type": "GENERIC", "step_index": 2, "status": "DONE"}])
        write_transcript(tr, steps)
        atomic_write_text(ledger, "First revision")
        self._post(p, ledger)
        self.assertEqual(process_hook(dict(p, invocationNum=1)), {})
        steps.extend([dict(call, step_index=3), {"type": "GENERIC", "step_index": 4, "status": "DONE"}])
        write_transcript(tr, steps)
        atomic_write_text(ledger, "Second revision")
        self.assertEqual(process_hook(dict(p, invocationNum=2)), {})
        atomic_write_text(ledger, "Manual revision")
        msg = self._assert_valid_injection(process_hook(dict(p, invocationNum=3)))
        self.assertIn("changed", msg)
        self.assertIn("Manual revision", msg)

    def test_promotion_accepts_ledger_and_preserves_source(self):
        _, ledger, _ = self._session("promote-ledger", body="# Deployment\n\nCI runs before every release.\n")
        self._cli("memory-save", "--target", ledger, "--name", "cache")
        src = ledger.read_bytes()
        result = self._cli("promote", "--source", ledger, "--workspace", self.workspace, "--name", "deployment",
                           "--summary", "Release policy", "--trigger", "Before deploy", "--keywords", "CI")
        card = common.parse_memory_card(Path(result["memory_path"]), include_body=True)
        self.assertEqual(card["type"], "reference")
        self.assertIn("CI runs before every release.", card["body"])
        self.assertNotIn(common.L2_INDEX_START, card["body"])
        self.assertEqual(ledger.read_bytes(), src)

    def test_internal_state_error_fails_open_without_reset(self):
        p, _, _ = self._session("unwritable-state")
        # A regular file at the directory path prevents atomic state persistence.
        obstruction = self.data_dir / "conversations"
        atomic_write_text(obstruction, "existing file")
        p.update(fullyIdle=True, terminationReason="NO_TOOL_CALL",
                 toolCall={"name": "write_file", "args": {"Path": str(self.workspace / "file")}})
        for script in ("pre_invocation", "post_tool_use", "stop_hook"):
            proc = subprocess.run([sys.executable, str(SCRIPTS_DIR / (script + ".py"))],
                                  input=json.dumps(p).encode(), capture_output=True, check=True)
            self.assertEqual(json.loads(proc.stdout), {})
            self.assertEqual(obstruction.read_bytes(), b"existing file")

    def test_host_tool_target_encoding(self):
        path = r"C:\Sample  Workspace\client\memory_ledger.md"
        for key in ("Path", "TargetFile", "AbsolutePath", "path", "file_path"):
            for value in (path, json.dumps(path), '"' + path + '"'):
                with self.subTest(key=key, value=value):
                    args = {key: "  " + value + "  "}
                    self.assertEqual(common.tool_target({"args": args}), path)
                    self.assertEqual(common.tool_target({"arguments": json.dumps(args)}), path)

    def test_host_transcript_write_suppresses_echo_and_stop(self):
        payload, ledger, transcript = self._session("host-write", body="Release A")
        process_hook(payload)
        for name in ("client.py", "server.py"):
            self._post(payload, self.workspace / name)
        state = common.load_state(self.data_dir, "host-write")
        self.assertEqual(state["workspace_edits_since_ledger_update"], 2)
        steps = build_linear_steps(1)
        steps.append({"type": "PLANNER_RESPONSE", "step_index": 1, "tool_calls": [
            {"name": "write_file", "args": {"Path": json.dumps(str(ledger))}},
        ]})
        steps.append({"type": "GENERIC", "step_index": 2, "status": "DONE"})
        write_transcript(transcript, steps)
        atomic_write_text(ledger, "Release B")
        info = common.parse_transcript(transcript)
        self.assertEqual(info["ledger_write_count"], 1)
        self.assertTrue(info["current_turn_has_ledger_write"])
        # Stop sees the transcript before PreInvocation records the update.
        self.assertEqual(self._stop(payload), {})
        self.assertEqual(process_hook(dict(payload, invocationNum=1)), {})
        self.assertEqual(self._stop(payload), {})
        state = common.load_state(self.data_dir, "host-write")
        self.assertEqual(state["last_ledger_update_turn"], 1)
        self.assertNotIn("last_stop_review_turn", state)

    def test_generic_receipt_offset_status_and_missing_result(self):
        _, ledger, tr = self._session("results")
        steps = build_linear_steps(1) + [
            {"step_index": 100, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [
                {"name": "read_file", "args": {"Path": "example.py"}},
                {"name": "edit_file", "args": {"Path": json.dumps(str(ledger))}},
            ]},
            {"step_index": 101, "source": "MODEL", "type": "GENERIC", "status": "DONE"},
        ]
        for result, count in (
            ({"status": "DONE", "content": "Made 1 replacement in ..."}, 1),
            ({"status": "ERROR", "error": "tool call denied by pre-tool hook"}, 0),
            ({"status": "DENIED"}, 0), ({"status": "FAILED"}, 0), ({"status": "RUNNING"}, 0),
            ({"status": "DONE", "error": "failed"}, 0), ({"status": "DONE", "error": None}, 0),
            ({}, 0), (None, 0),
        ):
            with self.subTest(result=result):
                receipts = [] if result is None else [{"step_index": 102, "source": "MODEL", "type": "GENERIC", **result}]
                write_transcript(tr, steps + receipts)
                info = common.parse_transcript(tr)
                self.assertEqual(info["current_turn_tool_calls"], 2)
                self.assertEqual(info["ledger_write_count"], count)
                self.assertEqual(info["current_turn_has_ledger_write"], bool(count))

    def test_generic_call_ids_override_offset_and_do_not_cross_turns(self):
        _, ledger, tr = self._session("by-id")
        write = {"name": "write_file", "arguments": json.dumps({"Path": str(ledger)})}
        plan = {"step_index": 10, "type": "PLANNER_RESPONSE", "tool_calls": [
            {"id": "write", "function": write}, {"tool_call_id": "read", "name": "read_file"}]}
        previous = [{"type": "USER_INPUT", "step_index": 0}, plan,
                    {"type": "GENERIC", "step_index": 11, "tool_call_id": "write", "status": "DONE"}]
        steps = previous + [{"type": "USER_INPUT", "step_index": 20}, dict(plan, step_index=21)]
        for status, count in (("FAILED", 0), ("DONE", 1), (None, 0)):
            with self.subTest(status=status):
                results = [{"type": "GENERIC", "step_index": 22, "id": "read", "status": "DONE"}]
                if status:
                    results.insert(0, {"type": "GENERIC", "step_index": 23, "tool_call_id": "write", "status": status})
                write_transcript(tr, steps + results)
                self.assertEqual(common.parse_transcript(tr)["ledger_write_count"], count)
        # An earlier turn's success cannot confirm this turn's pending call.
        write_transcript(tr, steps)
        self.assertEqual(common.parse_transcript(tr)["ledger_write_count"], 0)

    def test_transcript_matches_only_normalized_active_ledger(self):
        _, ledger, tr = self._session("active", body="Original")
        cwd = ledger.parent / "sub"
        cwd.mkdir()
        for path, count in ((str(ledger), 1), ("../memory_ledger.md", 1), ("memory_ledger.md", 0),
                            (str(self.workspace / ledger.name), 0), (str(ledger).swapcase(), int(os.name == "nt"))):
            for with_receipt in (False, True):
                with self.subTest(path=path, with_receipt=with_receipt):
                    steps = build_linear_steps(1) + [{"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [
                        {"name": "write_file", "args": {"Path": json.dumps(path)}}]}]
                    if with_receipt:
                        steps.append({"type": "GENERIC", "step_index": 2, "status": "DONE"})
                    write_transcript(tr, steps)
                    info = common.parse_transcript(tr, active_ledger=ledger, cwd=cwd)
                    self.assertEqual(info["ledger_write_count"], count if with_receipt else 0)
                    self.assertEqual(info["current_turn_has_ledger_write"], bool(count and with_receipt))
                    self.assertEqual(common.parse_transcript(tr)["ledger_write_count"], int(with_receipt))

    def test_unsuccessful_or_misplaced_write_keeps_stop_and_external_edit(self):
        for label, receipt in (
            ("denied", {"status": "ERROR", "error": "tool call denied by pre-tool hook"}),
            ("failed", {"status": "FAILED"}), ("running", {"status": "RUNNING"}),
            ("missing", None), ("other", {"status": "DONE"}),
        ):
            with self.subTest(label=label):
                p, ledger, tr = self._session(label, body="Baseline")
                process_hook(p)
                for name in ("main.py", "test.py"):
                    self._post(p, self.workspace / name)
                target = self.workspace / ledger.name if label == "other" else ledger
                steps = build_linear_steps(1) + [
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [
                        {"name": "read_file"}, {"name": "edit_file", "args": {"TargetFile": str(target)}}]},
                    {"step_index": 2, "type": "GENERIC", "status": "DONE"},
                ]
                if receipt:
                    steps.append({"step_index": 3, "type": "GENERIC", **receipt})
                write_transcript(tr, steps)
                self.assertEqual(self._stop(p).get("decision"), "continue")
                self.assertEqual(self._stop(p), {})
                atomic_write_text(ledger, "Manual revision")
                message = self._assert_valid_injection(process_hook(dict(p, invocationNum=1)))
                self.assertIn("triggers=changed", message)
                self.assertIn("Manual revision", message)
                self.assertEqual(process_hook(dict(p, invocationNum=2)), {})

    def test_project_receipt_uses_workspace_root_or_cwd_and_excludes_session(self):
        project = self.workspace / ".agents" / "context-anchor" / "memory_ledger.md"
        for label in ("workspace", "cwd", "inactive"):
            with self.subTest(label=label):
                p, session, tr = self._session(label, body="Session")
                atomic_write_text(project, "Project")
                path = project.relative_to(self.workspace)
                if label == "cwd":
                    p["cwd"] = str(project.parent)
                    path = project.name
                elif label == "inactive":
                    path = session
                self.assertIn("mode=project", self._assert_valid_injection(process_hook(p)))
                self._post(p, self.workspace / "main.py")
                self._post(p, self.workspace / "test.py")
                write_transcript(tr, build_linear_steps(1) + [
                    {"type": "PLANNER_RESPONSE", "step_index": 1, "tool_calls": [
                        {"name": "write_file", "args": {"Path": str(path)}}]},
                    {"type": "GENERIC", "step_index": 2, "status": "DONE"}])
                atomic_write_text(project, "Revision")
                if label == "inactive":
                    self.assertEqual(self._stop(p).get("decision"), "continue")
                    self.assertIn("changed", self._assert_valid_injection(process_hook(dict(p, invocationNum=1))))
                else:
                    self.assertEqual(self._stop(p), {})
                    self.assertEqual(process_hook(dict(p, invocationNum=1)), {})

    def test_successful_receipt_only_suppresses_its_own_revision(self):
        p, ledger, tr = self._session("one-success", body="Baseline")
        process_hook(p)
        call = {"name": "edit_file", "args": {"Path": str(ledger)}}
        steps = build_linear_steps(1) + [
            {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [call]},
            {"step_index": 2, "type": "GENERIC", "status": "DONE"}]
        write_transcript(tr, steps)
        atomic_write_text(ledger, "Self edit")
        self.assertEqual(process_hook(dict(p, invocationNum=1)), {})
        steps.extend([{"step_index": 3, "type": "PLANNER_RESPONSE", "tool_calls": [call]},
                      {"step_index": 4, "type": "GENERIC", "status": "ERROR", "error": "denied"}])
        write_transcript(tr, steps)
        atomic_write_text(ledger, "External edit")
        msg = self._assert_valid_injection(process_hook(dict(p, invocationNum=2)))
        self.assertIn("triggers=changed", msg)
        self.assertIn("External edit", msg)

    def test_host_request_wrappers_preserve_both_prior_turns_for_recall(self):
        payload, ledger, transcript = self._session("host-recall", prompt="continue")
        inputs = ["Review the parser", "Check the serializer", "continue"]
        wrapped = [f"<user_request>\n{text}\n</USER_REQUEST>\n"
                   "<ADDITIONAL_METADATA>\nActive tab: telemetry.py\n</ADDITIONAL_METADATA>" for text in inputs]
        write_transcript(transcript, [{"type": "USER_INPUT", "content": text, "step_index": i}
                                      for i, text in enumerate(wrapped)])
        info = common.parse_transcript(transcript)
        self.assertEqual(info["recent_user_inputs"], inputs)
        self.assertEqual(common.recall_context("continue", info, ""), "\n".join(inputs[:2]))
        for keyword in ("parser", "serializer", "telemetry"):
            atomic_write_text(ledger.parent / "memories" / (keyword + ".md"),
                              f"---\nkeywords: [{keyword}]\n---\n# {keyword}")
        message = self._assert_valid_injection(process_hook(payload))
        hints = message.split("Matched cards for this turn.", 1)[1]
        self.assertIn("parser.md", hints)
        self.assertIn("serializer.md", hints)
        self.assertNotIn("telemetry.md", hints)

    def test_host_metadata_without_request_wrapper(self):
        _, _, transcript = self._session("plain-request")
        write_transcript(transcript, [
            {"type": "USER_INPUT", "content": "  First request  "},
            {"type": "USER_INPUT", "content": "  Second request\n<additional_metadata>\nIDE tab\n"
             "</ADDITIONAL_METADATA>\n<ADDITIONAL_METADATA>timestamp</additional_metadata>  "},
        ])
        self.assertEqual(common.parse_transcript(transcript)["recent_user_inputs"], ["First request", "Second request"])

    def test_corrupt_user_config_uses_defaults_and_keeps_hooks_active(self):
        payload, ledger, _ = self._session("config-recovery", prompt="分阶段实现图册")
        config = self.data_dir / "config.json"
        atomic_write_text(config, '{"auto_start":')
        self.assertEqual(common.load_config(data_dir=self.data_dir), common.DEFAULT_CONFIG)
        self.assertIn("initialized", self._assert_valid_injection(process_hook(payload)))
        self.assertTrue(ledger.is_file())
        self._post(payload, self.workspace / "client.py")
        self.assertEqual(self._stop(payload)["decision"], "continue")
        self.assertEqual(config.read_text(encoding="utf-8"), '{"auto_start":')

    def test_corrupt_registry_entry_preserves_valid_parent_lookup(self):
        parent, _, _ = self._session("healthy-parent", body="Confirmed release baseline")
        process_hook(parent)
        bad = self.data_dir / "registry" / "damaged.json"
        atomic_write_text(bad, "{")
        registry = load_registry(self.data_dir)
        self.assertEqual([entry["conversationId"] for entry in registry["conversations"]], ["healthy-parent"])
        child, _, _ = self._session("healthy-child")
        message = self._assert_valid_injection(process_hook(dict(child, parentConversationId="healthy-parent")))
        self.assertIn("inherited", message)
        self.assertIn("Confirmed release baseline", message)
        self.assertEqual(bad.read_bytes(), b"{")

    def test_corrupt_conversation_state_resets_only_affected_session(self):
        p, ledger, _ = self._session("state-recovery", body="Confirmed baseline")
        process_hook(p)
        states = self.data_dir / "conversations"
        sibling = states / "sibling.json"
        common.atomic_write_json(sibling, {"last_injected_turn": 4})
        snapshot = sibling.read_bytes()
        path = states / "state-recovery.json"
        atomic_write_text(path, "{")
        self.assertEqual(common.load_state(self.data_dir, "state-recovery"), {})
        self.assertIn("Confirmed baseline", self._assert_valid_injection(process_hook(p)))
        self.assertEqual(json.loads(path.read_bytes())["ledger_path"], str(ledger))
        self.assertEqual(ledger.read_text(encoding="utf-8"), "Confirmed baseline")
        self.assertEqual(sibling.read_bytes(), snapshot)

        # Once migrated, a damaged current file must not revive stale v0.3 counters.
        legacy_id = "Legacy-Session"
        common.atomic_write_json(self.data_dir / "registry.v03.json", {"conversations": [{"conversationId": legacy_id}]})
        common.atomic_write_json(states / f"{legacy_id}.json", {"last_injected_turn": 12})
        common.save_state(self.data_dir, legacy_id, {})
        atomic_write_text(states / f"{common._safe_conv_id(legacy_id)}.json", "{")
        self.assertEqual(common.load_state(self.data_dir, legacy_id), {})

    def test_optional_json_read_rejects_non_objects_and_io_errors(self):
        path = self.root / "optional.json"
        for raw in (b"[]", b"null", b"42", b"\xff"):
            with self.subTest(raw=raw):
                path.write_bytes(raw)
                self.assertIsNone(common._read_json_file(path))
        with patch.object(Path, "read_text", side_effect=PermissionError):
            self.assertIsNone(common._read_json_file(path))

    def _verify_install(self, dest, interpreter):
        hooks = json.loads((dest / "hooks.json").read_bytes())["context-anchor"]
        for name, event in hooks.items():
            for group in event:
                for handler in group.get("hooks", [group]):
                    command, script, *flags = handler["command"].split()
                    self.assertEqual(command, interpreter)
                    self.assertTrue((dest / script).is_file())
                    self.assertEqual(flags, ["--guard"] if name == "PreToolUse" else [])
                    if name == "PreToolUse":
                        payload = {"toolCall": {"name": "write_file", "args": {
                            "Path": str(dest / "wrong.md"), "Content": DEFAULT_LEDGER_TEMPLATE}},
                            "artifactDirectoryPath": str(dest / "session"), "workspacePaths": [str(self.workspace)]}
                        proc = subprocess.run([sys.executable, "-B", script, *flags], cwd=dest, check=True,
                                              input=json.dumps(payload).encode(), capture_output=True)
                        self.assertEqual(json.loads(proc.stdout)["decision"], "deny")
        for filename in ("common.py", "recall.py", "pre_invocation.py", "post_tool_use.py", "stop_hook.py", "ledger_tool.py"):
            self.assertEqual((dest / "scripts" / filename).read_bytes(), (SCRIPTS_DIR / filename).read_bytes())

    def test_powershell_installer_refresh(self):
        shell = shutil.which("pwsh")
        if not shell:
            self.skipTest("PowerShell is unavailable")
        dest = self.root / "installed plugin"
        dest.mkdir()
        self.assertEqual(dest.resolve().parent, self.root.resolve())
        cmd = [shell, "-NoProfile", "-File", str(SCRIPTS_DIR / "install.ps1"), "-TargetDir", str(dest), "-Force"]
        subprocess.run(cmd, capture_output=True, check=True)
        self._verify_install(dest, "python")

    def test_bash_installer_python3_only(self):
        shell = shutil.which("bash")
        if os.name == "nt":
            git = shutil.which("git")
            git_bash = Path(git).resolve().parents[1] / "bin" / "bash.exe" if git else None
            if git_bash and git_bash.is_file():
                shell = str(git_bash)
        if not shell:
            self.skipTest("Bash is unavailable")
        dest = self.root / "shell plugin"
        shims = self.root / "bin"
        shims.mkdir()
        python3 = shims / "python3"
        atomic_write_text(python3, "#!/bin/sh\nexec " + shlex.quote(Path(sys.executable).as_posix()) + ' "$@"\n')
        python3.chmod(0o755)
        # Supply only the installer's core utilities and python3 in its executable search path.
        setup = (
            'set -eu\nshell=$(command -v bash)\n'
            'for name in dirname mkdir rm cp chmod; do\n'
            '  printf \'#!/bin/sh\\nexec "%s" "$@"\\n\' "$(command -v "$name")" > "$1/$name"\n'
            '  chmod +x "$1/$name"\ndone\n'
            'PATH="$(cd "$1" && pwd)" "$shell" "$2" --target "$3"\n'
        )
        self.assertEqual(dest.resolve().parent, self.root.resolve())
        proc = subprocess.run([shell, "-c", setup, "test", shims.as_posix(), (SCRIPTS_DIR / "install.sh").as_posix(),
                               dest.name], cwd=self.root, capture_output=True)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode(errors="replace"))
        self._verify_install(dest, "python3")
        self.assertNotIn(b"\r\n", (dest / "hooks.json").read_bytes())


    def test_case_distinct_registry_entries_and_v03_state(self):
        original = {"conversationId": "Session-A", "updatedAt": "2025-03-17T12:00:00Z"}
        common.atomic_write_json(self.data_dir / "registry.json", {"conversations": [original]})
        common.atomic_write_json(self.data_dir / "conversations" / "Session-A.json", {"last_injected_turn": 3})
        self.assertEqual(common.load_state(self.data_dir, "Session-A")["last_injected_turn"], 3)
        load_registry(self.data_dir)
        self.assertEqual(common.load_state(self.data_dir, "Session-A")["last_injected_turn"], 3)
        common.update_registry(self.data_dir, {"conversationId": "session-a"})
        entries = load_registry(self.data_dir)["conversations"]
        self.assertEqual({e["conversationId"] for e in entries}, {"Session-A", "session-a"})
        self.assertEqual(len(list((self.data_dir / "registry").glob("*.json"))), 2)

    def test_workspace_paths_keep_spaces_and_no_workspace_stays_private(self):
        self._set_user_config({"activation_mode": "eager"})
        workspace = self.root / "Sample  Workspace"
        workspace.mkdir()
        p, ledger, _ = self._session("path-test", workspace=workspace)
        card = Path(self._cli("workspace-path", "--workspace", workspace)["workspace_memories_dir"]) / "api  v2.md"
        atomic_write_text(card, "# API\nRead the contract.")
        self.assertIn(str(card), self._assert_valid_injection(process_hook(p)))
        art, tr = self._conv_dirs("no-root")
        write_transcript(tr, build_linear_steps(1))
        msg = self._assert_valid_injection(process_hook(self._payload("no-root", art, tr)))
        self.assertNotIn("workspace_memories_dir=", msg)
        self.assertNotIn(str(card), msg)
        self.assertIsNone(common.workspace_memories_dir(self.data_dir, "__no_workspace__"))

    def _guard_decision(self, payload, path, text, tool="write_file"):
        fields = {
            "write_file": {"Content": text},
            "edit_file": {"Edits": [{"Replacement": "first"}, {"Replacement": text}]},
            "multi_replace_file_content": {"ReplacementChunks": [
                {"ReplacementContent": "first"}, {"ReplacementContent": text}]},
        }
        call = {"name": tool, "args": {"Path": str(path), **fields[tool]}}
        return guard_memory_write(dict(payload, toolCall=call))["decision"]

    def test_prefixed_ledgers_require_the_active_path_for_all_payloads(self):
        p, ledger, _ = self._session("prefixed", body="Current")
        inherited = "<!-- context-anchor: inherited_from=parent -->\n"
        paused = "<!-- context-anchor: paused -->\n"
        other = self.workspace / "other.md"
        for tool in ("write_file", "edit_file", "multi_replace_file_content"):
            for prefix in (inherited, paused, inherited + paused, paused + inherited + paused):
                with self.subTest(tool=tool, prefix=prefix):
                    body = prefix + DEFAULT_LEDGER_TEMPLATE
                    self.assertEqual(self._guard_decision(p, ledger, body, tool), "allow")
                    self.assertEqual(self._guard_decision(p, other, body, tool), "deny")
            self.assertEqual(self._guard_decision(p, other, "<!-- ordinary note -->\n# Notes", tool), "allow")

    def test_equivalent_card_paths_keep_both_stores_protected(self):
        p, ledger, _ = self._session("equivalent")
        workspace = Path(self._cli("workspace-path", "--workspace", self.workspace)["workspace_memories_dir"])
        stores = (ledger.parent / "memories", workspace)
        for store in stores:
            (store / "sub").mkdir(parents=True)
            for path in ("../memories/x.md", "./sub/../x.md", "./x.md", str(store / ".." / "memories" / "x.md")):
                with self.subTest(store=store, path=path):
                    event = dict(p, cwd=str(store))
                    self.assertEqual(self._guard_decision(event, path, "Ordinary text"), "allow")
                    self.assertEqual(self._guard_decision(event, path, "保密资料"), "deny")
        self.assertEqual(self._guard_decision(p, self.workspace / "memories" / "x.md", "保密资料"), "allow")
        atomic_write_text(self.workspace / ".codex-bridge-local-only", "")
        for store in stores:
            self.assertEqual(self._guard_decision(p, store / ".." / "memories" / "x.md", "Plain"), "deny")

    def test_card_guard_rejects_links_and_resolved_directory_escape(self):
        p, ledger, _ = self._session("links")
        card = ledger.parent / "memories" / "x.md"
        self.assertEqual(self._guard_decision(p, card, "Plain"), "allow")
        # Windows symlink creation may require privileges. Simulate each filesystem result independently.
        with patch.object(Path, "is_symlink", return_value=True):
            self.assertEqual(self._guard_decision(p, card, "Plain"), "deny")
        with patch.object(Path, "resolve", return_value=self.workspace / "elsewhere" / "x.md"):
            self.assertEqual(self._guard_decision(p, card, "Plain"), "deny")

    def _assert_memory_policy(self, name, text, sensitive):
        p, ledger, _ = self._session(name, prompt="review", body=text)
        self.assertEqual(self._guard_decision(p, ledger, text), "deny" if sensitive else "allow")
        message = self._assert_valid_injection(process_hook(p))
        self.assertEqual("账本含敏感内容" in message, sensitive)
        self.assertEqual(text in message, not sensitive)
        result = self._cli("memory-save", "--workspace", self.workspace, "--name", name, "--body", text,
                           code=2 if sensitive else 0)
        self.assertEqual(result["status"], "private_content" if sensitive else "saved")
        key = common.normalize_workspace_key(p["workspacePaths"])
        directory = common.workspace_memories_dir(self.data_dir, key)
        card = directory / (name + ".md")
        self.assertEqual(card.exists(), not sensitive)
        if sensitive:
            # An externally created card must be filtered even if it bypassed the guard and CLI.
            atomic_write_text(card, text)
        self.assertEqual(common.parse_memory_card(card)["sensitive"], sensitive)
        common.touch_workspace(directory, key)
        index = (directory.parent / "MEMORY.md").read_text(encoding="utf-8")
        self.assertEqual(card.name in index, not sensitive)

    def test_value_free_policy_lines_across_guard_injection_cards_and_cli(self):
        allowed = ("不要提交 private key", "不要提交密钥", "不要提交私钥",
                   "- 不要提交 private key。\n* 禁止上传密钥\n1. 请勿公开私钥。",
                   "## Rules\n- Never commit private keys.\n- Do not upload private keys.",
                   "严禁提交密钥！", "不要提交密码", "不要提交令牌",
                   "- 不要提交密钥\n- 运行测试\n\n## Next\n整理结果")
        denied = ("private key", "密钥", "私钥", "本次不要提交密钥", "不要提交密钥.csv",
                  "不要提交密钥（第 2 组）", "不要提交私钥，另有说明", "不要提交私钥。补充说明",
                  "不要提交 private key: sample", "不要提交 private key＝sample", "不要提交 private key /tmp/sample",
                  "不要提交 private key\n  = sample", "不要提交 private key\n  sample",
                  "不要提交密钥\n\n= 3", "不要提交密钥\n- 路径：/sample", "不要提交密钥\n\n具体内容：sample",
                  "- 不要提交密钥\n  - 具体内容", "- 不要提交私钥\n- 值：sample",
                  "- 不要提交密钥\n- 私钥", "1. 不要提交密钥\n2. 令牌：sample",
                  "不要提交 private key\n- token=sample", "Never commit private keys: sample",
                  "不要提交密钥\n- **password**: sample", "不要提交密钥\n- 私钥")
        allowed += ("- 不要提交 `private key`", "- Never commit `private keys`.",
                    "## 2. Hard Constraints\n- 不要提交 private key\n- 不要提交密钥\n"
                    "- 仅使用标准库（Why: 零依赖）\n- 保持 UTF-8/LF 编码",
                    "不要提交密钥\n禁止上传私钥", "## Rules\n  - 不要提交密钥\n- 不要提交私钥")
        denied += ("`private key`", "不要提交 `private key", "不要提交 private key`",
                   "Never commit `private keys", "Never commit private keys`",
                   "不要提交 `private key`：", "不要提交 `private key` sample",
                   "不要提交 `private key` /tmp/sample", "不要提交 `private key`（另有说明）",
                   "Never commit `private keys`: sample", "不要提交 `private key`=sample")
        for policy in ("不要提交私钥", "不要提交 `private key`", "Never commit `private keys`"):
            for first in ("- 不要提交密钥\n", "- 不要提交 `private key`\n\n"):
                allowed += (first + "- " + policy,)
                denied += (first + "  - " + policy, first + policy)
            denied += ("不要提交密钥\n  " + policy, "不要提交密钥\n  - " + policy)

        prefix = "## 2. Hard Constraints\n- 不要提交 `private key`\n- "
        allowed += tuple(prefix + s for s in ("仅使用标准库（Why: 零依赖）", "目标：仅用标准库", "规则：保持兼容",
                                             "保持 UTF-8/LF 编码", "仅改 scripts/recall.py"))
        labels = ("值", "内容", "具体内容", "详情", "明文", "路径", "位置", "文件", "目录", "示例", "样例",
                  "value", "content", "detail", "path", "file", "location", "example", "sample")
        denied += tuple(prefix + label + ("：" if not label.isascii() else ": ") + "sample" for label in labels)
        denied += tuple(prefix + s for s in ("参数=sample", "参数＝sample", "http://example.invalid",
                                            "https://example.invalid", "/tmp/sample", "~/sample", r"C:\temp\sample",
                                            "C:/temp/sample", "../notes", "src/../notes", ".ssh/sample", ".hidden",
                                            "src/.hidden", r"folder\sample", "规则：/tmp/sample", "规则：值：sample",
                                            "目标：私钥", "规则：密钥", "规则：private key"))
        for blocked, cases in ((False, allowed), (True, denied)):
            for index, text in enumerate(cases):
                with self.subTest(blocked=blocked, index=index):
                    self.assertTrue(common.PRIVATE.search(text))
                    self.assertEqual(common.has_private_content(text), blocked)
                    # An earlier allowed card can contain the same bare word
                    # as a denied ledger. Keep the injection assertions isolated.
                    name = f"rule-{int(blocked)}-{index}"
                    with patch.object(self, "workspace", self.workspace / name):
                        self.workspace.mkdir()
                        self._assert_memory_policy(name, text, blocked)

    def test_escaped_json_checks_the_same_memory_boundaries(self):
        for key in ("token", "api_key", "accessToken", "密码"):
            text = json.dumps({key: "fixture-only"})
            for depth in range(4):
                with self.subTest(key=key, depth=depth):
                    self.assertTrue(common.has_private_content(text))
                    self.assertTrue(common.has_credential_content(text))
                    self.assertTrue(common.has_private_content("ordinary log: " + text))
                text = json.dumps(text)
        nested = json.dumps(json.dumps({"token": "fixture-only"}))
        self._assert_memory_policy("encoded-log", nested, True)
        for i, separator in enumerate(("\n", "\t", "\r\n", "\r", "\b", "\f")):
            text = '日志 "test"' + separator + "token=" + "fixture-only"
            for depth in range(1, 8):
                text = json.dumps(text)
                with self.subTest(separator=i, depth=depth):
                    self.assertTrue(common.has_private_content(text))
                    self.assertTrue(common.has_credential_content(text))
                    if depth > 4:
                        continue  # Check the decoding limit separately from downstream behavior.
                    name = f"control-{i}-{depth}"
                    self._assert_memory_policy(name, text, True)
                    self.assertEqual(recall.prior_requests({"requests": [(0, text)]}, "继续", True), "")
                    # Exercise Stop directly, before PreInvocation can suppress the turn.
                    payload, _, _ = self._session(name + "-stop", prompt="更正：" + text, body="Baseline")
                    self.assertEqual(self._stop(payload), {})
        for text in (json.dumps(json.dumps({"secret_scan": "enabled"})),
                     r"D:\workspace\utils\example", r'\"token rotation\"', "不要提交 private key"):
            self.assertFalse(common.has_private_content(text))
            self.assertFalse(common.has_credential_content(text))

    def test_windows_paths_and_regex_references_survive_log_checks(self):
        payload, ledger, _ = self._session("literal-log", prompt="review")
        for i, literal in enumerate((r"C:\new\test\readme.txt", r"D:\notes\repo\temp",
                                     r"\\server\share\report.md", r"\1", r"\2")):
            text = literal
            for depth in range(7):
                with self.subTest(literal=i, depth=depth):
                    self.assertFalse(common.has_private_content(text))
                    self.assertFalse(common.has_credential_content(text))
                    self.assertEqual(self._guard_decision(payload, ledger, text), "allow")
                text = json.dumps(text)
        payload, _, _ = self._session("ordinary-stop", prompt="更正：修改标题", body="Baseline")
        self.assertEqual(self._stop(payload)["decision"], "continue")
        self.assertIn("ordinary log", recall.prior_requests({"requests": [(0, "ordinary log")]}, "继续", True))

    def test_policy_code_spans_preserve_credential_and_indentation_checks(self):
        for policy in ("不要提交 private key", "不要提交 `private key`", "Never commit `private keys`"):
            first = "- " + policy + "\r\n\r\n"
            for lead, denied in (("- ", False), ("1. ", False), ("  - ", True), ("\t* ", True), ("", True)):
                text = first + lead + policy
                self.assertEqual(common.has_credential_content(text), denied)
                self.assertEqual(common.has_private_content(text), denied)
            for suffix in (": sample", "＝sample", " /tmp/notes", " (notes)", "\n- path: sample"):
                self.assertTrue(common.has_credential_content(policy + suffix))
                self.assertTrue(common.has_private_content(policy + suffix))

    def test_policy_edits_check_each_segment_and_preserve_higher_priority_denials(self):
        policy = "不要提交 private key"
        p, ledger, _ = self._session("policy-edits", body="Current")
        session = common.resolve_memories_dir(ledger)
        store = common.workspace_memories_dir(self.data_dir, common.normalize_workspace_key(p["workspacePaths"]))
        for target in (ledger, session / "policy.md", store / "policy.md"):
            for tool in ("write_file", "edit_file", "multi_replace_file_content"):
                self.assertEqual(self._guard_decision(p, target, policy, tool), "allow")
                self.assertEqual(self._guard_decision(p, target, policy + "：sample", tool), "deny")
            for first, second in ((policy, "密码"), ("保密资料", policy), (policy, "token=sample")):
                for tool, edits, field in (("edit_file", "Edits", "Replacement"),
                                           ("multi_replace_file_content", "ReplacementChunks", "ReplacementContent")):
                    call = dict(name=tool, args={"Path": str(target), edits: [{field: first}, {field: second}]})
                    result = guard_memory_write(dict(p, toolCall=call))
                    self.assertEqual(result["decision"], "deny")
                    self.assertEqual("凭据" in result["reason"], first == policy)
        for name in ("不要提交保密资料", "不要提交 private key"):
            path = session / (name + ".md")
            self.assertEqual(self._guard_decision(p, path, policy), "deny")
            atomic_write_text(path, policy)
            self.assertTrue(common.parse_memory_card(path)["sensitive"])
            self.assertEqual(self._cli("memory-save", "--workspace", self.workspace, "--name", name,
                                       "--body", policy, code=2)["status"], "private_content")
        for i, restricted in enumerate((self.workspace / "保密资料", self.workspace / "marked" / "child")):
            if i:
                atomic_write_text(restricted.parent / ".codex-bridge-local-only", "")
            event, path, _ = self._session(f"restricted-{i}", workspace=restricted)
            self.assertEqual(self._guard_decision(event, path, policy), "deny")
            self.assertEqual(self._cli("memory-save", "--workspace", restricted, "--name", "policy",
                                       "--body", policy, code=2)["status"], "local_only")
        refusal, path, _ = self._session("policy-refusal", prompt="别写入记忆")
        process_hook(refusal)
        self.assertEqual(self._guard_decision(refusal, path, policy), "deny")

    def test_policy_session_index_promotion_fork_and_recall(self):
        parent, ledger, _ = self._session("policy-parent", prompt="review", body="## Rules\n- 不要提交实验数据")
        saved = self._cli("memory-save", "--target", ledger, "--name", "policy", "--keywords", "review",
                          "--body", "不要提交审稿意见")
        self.assertFalse(common.has_private_content(ledger.read_text("utf8")))
        self.assertTrue(self._cli("memory-list", "--target", ledger)["l2_index_in_sync"])
        promoted = self._cli("promote", "--source", saved["memory_path"], "--workspace", self.workspace,
                             "--name", "promoted")
        self.assertEqual(promoted["status"], "promoted")
        source = Path(saved["memory_path"])
        atomic_write_text(source.with_name("blocked.md"), "不要提交私钥：sample")
        message = self._assert_valid_injection(process_hook(parent))
        self.assertIn("不要提交审稿意见", message)
        self.assertIn("不要提交实验数据", message)
        self.assertNotIn("blocked.md", message)
        child, child_ledger, _ = self._session("policy-child", prompt="review")
        message = self._assert_valid_injection(process_hook(dict(child, parentConversationId="policy-parent")))
        self.assertIn("inherited", message)
        self.assertIn("不要提交实验数据", message)
        copied = common.resolve_memories_dir(child_ledger)
        self.assertEqual((copied / "policy.md").read_bytes(), source.read_bytes())
        self.assertFalse((copied / "blocked.md").exists())
        resumed, _, _ = self._session("policy-reader", prompt="继续上次的会话")
        self.assertIn("不要提交实验数据", self._assert_valid_injection(process_hook(resumed)))

    def test_markdown_credential_assignments_and_unassigned_terms(self):
        allowed = ("**Cookie** policy", "`api_key` rotation", "_password_ hashing", "monkeytoken: example")
        denied = ("**Password**: sample-only", "`api_key` = sample-only", "*passwd*：sample-only",
                  "__Cookie__＝sample-only", '_"secret"_ : sample-only', "***Token***=sample-only",
                  '`"api-key"`: sample-only', "access_token=sample-only")
        for text in allowed + denied:
            with self.subTest(text=text):
                self.assertEqual(bool(common.PRIVATE.search(text)), text in denied)
        self._assert_memory_policy("markdown-safe", ", ".join(allowed), False)
        for i, text in enumerate(denied[:2]):
            with self.subTest(text=text):
                self._assert_memory_policy(f"markdown-blocked-{i}", text, True)

    def test_authentication_discussion_and_standalone_credentials(self):
        allowed = ["risk-based-authentication", "graphghp_example", "Bearer token rotation"]
        allowed.extend("Bearer " + word for word in (
            "auth", "header", "scheme", "authentication", "authorization", "flow", "prefix", "format"))
        denied = ("sk-" + "x" * 12, "ghp_example", "Bearer sample-only", "Bearer eyJhbGci...",
                  "Bearer token-example", "Bearer auth.example", "Authorization: Bearer abc123")
        for text in [*allowed, *denied]:
            with self.subTest(text=text):
                self.assertEqual(bool(common.PRIVATE.search(text)), text in denied)
        self._assert_memory_policy("auth-safe", ", ".join(allowed), False)
        self._assert_memory_policy("auth-blocked", "Bearer sample-only", True)

    def test_mixed_id_receipts_preserve_stop_and_external_changes(self):
        for swapped in (True, False):
            with self.subTest(swapped=swapped):
                p, ledger, tr = self._session(f"mixed-id-{swapped}", body="Baseline")
                process_hook(p)
                for name in ("a.py", "b.py"):
                    self._post(p, self.workspace / name)
                write = {"name": "edit_file", "args": {"Path": str(ledger)}}
                read = {"name": "read_file", "id": "r"}
                steps = build_linear_steps(1) + [
                    {"type": "PLANNER_RESPONSE", "step_index": 1, "tool_calls": [write, read]},
                    {"type": "GENERIC", "step_index": 2, "status": "DONE", **({"id": "r"} if swapped else {})},
                    {"type": "GENERIC", "step_index": 3, "status": "ERROR", **({} if swapped else {"id": "r"})}]
                write_transcript(tr, steps)
                info = common.parse_transcript(tr, active_ledger=ledger)
                with self.subTest(check="count"):
                    self.assertEqual(info["ledger_write_count"], int(not swapped))
                    self.assertEqual(info["current_turn_has_ledger_write"], not swapped)
                with self.subTest(check="stop"):
                    self.assertEqual(self._stop(p).get("decision"), "continue" if swapped else None)
                    self.assertEqual(self._stop(p), {})
                atomic_write_text(ledger, "Manual revision" if swapped else "Model revision")
                result = process_hook(dict(p, invocationNum=1))
                if swapped:
                    msg = self._assert_valid_injection(result)
                    self.assertIn("triggers=changed", msg)
                    self.assertIn("Manual revision", msg)
                else:
                    self.assertEqual(result, {})

    def test_identified_receipt_cannot_also_confirm_an_anonymous_write(self):
        _, ledger, tr = self._session("exclusive")
        write = {"name": "write_file", "args": {"Path": str(ledger)}}
        plan = {"type": "PLANNER_RESPONSE", "step_index": 1, "tool_calls": [write, dict(write, id="w")]}
        receipt = {"type": "GENERIC", "step_index": 2, "status": "DONE"}
        for result, count in ((dict(receipt, tool_call_id="w"), 1), (dict(receipt, id="unrelated"), 0),
                              (receipt, 1), (None, 0)):
            with self.subTest(result=result):
                write_transcript(tr, build_linear_steps(1) + [plan] + ([result] if result else []))
                self.assertEqual(common.parse_transcript(tr, active_ledger=ledger)["ledger_write_count"], count)
        write_transcript(tr, build_linear_steps(1) + [receipt, plan])
        self.assertEqual(common.parse_transcript(tr, active_ledger=ledger)["ledger_write_count"], 0)

    def test_self_write_hash_is_consumed_before_manual_undo(self):
        for observe_self in (True, False):
            with self.subTest(observe_self=observe_self):
                p, ledger, _ = self._session(f"undo-{observe_self}", body="Baseline")
                process_hook(p)
                atomic_write_text(ledger, "Revision A")
                self._post(p, ledger)
                if observe_self:
                    self.assertEqual(process_hook(dict(p, invocationNum=1)), {})
                for i, text in enumerate(("Revision B", "Revision A"), 2):
                    atomic_write_text(ledger, text)
                    msg = self._assert_valid_injection(process_hook(dict(p, invocationNum=i)))
                    self.assertIn("triggers=changed", msg)
                    self.assertIn(text, msg)
                    self.assertIsNone(common.load_state(self.data_dir, p["conversationId"])["last_self_write_hash"])
                self.assertEqual(process_hook(dict(p, invocationNum=4)), {})

    def test_late_receipt_does_not_hide_an_external_edit(self):
        for observe_self in (True, False):
            with self.subTest(observe_self=observe_self):
                p, ledger, tr = self._session(f"late-{observe_self}", body="Baseline")
                process_hook(p)
                steps = build_linear_steps(1) + [
                    {"type": "PLANNER_RESPONSE", "step_index": 1, "tool_calls": [
                        {"name": "read_file"}, {"name": "edit_file", "args": {"Path": str(ledger)}}]},
                    {"type": "GENERIC", "step_index": 2, "status": "DONE"}]
                write_transcript(tr, steps)
                self.assertEqual(common.parse_transcript(tr)["ledger_write_count"], 0)
                atomic_write_text(ledger, "Revision A")
                self._post(p, ledger)
                if observe_self:
                    self.assertEqual(process_hook(dict(p, invocationNum=1)), {})
                with self.subTest(check="reservation"):
                    state = common.load_state(self.data_dir, p["conversationId"])
                    self.assertEqual(state["observed_write_count"], 1)
                    if observe_self:
                        self.assertIsNone(state["last_self_write_hash"])
                steps.append({"type": "GENERIC", "step_index": 3, "status": "DONE"})
                write_transcript(tr, steps)
                atomic_write_text(ledger, "External C")
                msg = self._assert_valid_injection(process_hook(dict(p, invocationNum=2)))
                self.assertIn("triggers=changed", msg)
                self.assertIn("External C", msg)
                self.assertEqual(process_hook(dict(p, invocationNum=3)), {})

    def test_write_count_reservations_survive_lag_and_reset_next_turn(self):
        p, ledger, tr = self._session("reserve", body="Baseline")
        process_hook(p)
        write = {"name": "edit_file", "args": {"Path": str(ledger)}}
        steps = build_linear_steps(1) + [
            {"type": "PLANNER_RESPONSE", "step_index": 1, "tool_calls": [{"name": "read_file"}, write, write]},
            {"type": "GENERIC", "step_index": 2, "status": "DONE"}]
        write_transcript(tr, steps)
        for i in (1, 2):
            atomic_write_text(ledger, f"Self {i}")
            self._post(p, ledger)
            self.assertEqual(process_hook(dict(p, invocationNum=i)), {})
            self.assertEqual(common.load_state(self.data_dir, "reserve")["observed_write_count"], i)
        steps.extend({"type": "GENERIC", "step_index": i, "status": "DONE"} for i in (3, 4))
        steps.extend([{"type": "PLANNER_RESPONSE", "step_index": 5, "tool_calls": [write]},
                      {"type": "GENERIC", "step_index": 6, "status": "DONE"}])
        write_transcript(tr, steps)
        atomic_write_text(ledger, "Self without post")
        self.assertEqual(process_hook(dict(p, invocationNum=3)), {})
        self.assertEqual(common.load_state(self.data_dir, "reserve")["observed_write_count"], 3)
        write_transcript(tr, steps + [{"type": "USER_INPUT", "step_index": 7, "content": "Next"}])
        process_hook(dict(p, lastUserInput="Next"))
        state = common.load_state(self.data_dir, "reserve")
        self.assertEqual((state["observed_write_turn"], state["observed_write_count"]), (2, 0))
        atomic_write_text(ledger, "Next turn self edit")
        self._post(p, ledger)
        self.assertEqual(common.load_state(self.data_dir, "reserve")["observed_write_count"], 1)

    def test_camel_case_credentials_require_assignment_and_a_real_word_boundary(self):
        keys = ("accessToken", "refreshToken", "clientSecret", "dbPassword", "apiKey", "access_token",
                "DBPassword", "APIToken", "OAuth2Token", "IDToken")
        for idx, key in enumerate(keys):
            for i, text in enumerate((json.dumps({key: "sample-only"}), f"{key}=sample-only")):
                with self.subTest(key=key, text=text):
                    self._assert_memory_policy(f"field-{idx}-{i}", text, True)
        self._assert_memory_policy(
            "field-safe",
            "monkeytoken: example, accessToken rotation, dbPassword rules, OAuth2Token lifecycle, IDToken format",
            False,
        )

    def test_bearer_technical_suffixes_and_opening_brackets(self):
        allowed = ("Bearer token-based authentication", "Bearer tokens-based authentication",
                   "Bearer tokens（RFC 6750）", "Bearer token (RFC 6750)", "Bearer token(RFC 6750)",
                   "Bearer token[RFC 6750]", "Bearer token【RFC 6750】")
        for text in allowed:
            with self.subTest(text=text):
                self.assertIsNone(common.PRIVATE.search(text))
        self._assert_memory_policy("bearer-terms", ", ".join(allowed), False)
        for text in ("Bearer token-based-example", "Bearer token-example", "Bearer sample-only",
                     "Bearer auth.example", "Bearer eyJhbGci...", "Authorization: Bearer abc123"):
            with self.subTest(text=text):
                self.assertIsNotNone(common.PRIVATE.search(text))

    def test_reordered_named_read_and_anonymous_write_outcomes(self):
        for read_status, write_status in (("DONE", "ERROR"), ("DONE", "DONE"), ("ERROR", "DONE"), ("DONE", None)):
            with self.subTest(read=read_status, write=write_status):
                p, ledger, tr = self._session(f"order-{read_status}-{write_status}", body="Baseline")
                process_hook(p)
                self._post(p, self.workspace / "first.py")
                self._post(p, self.workspace / "second.py")
                steps = build_linear_steps(1) + [
                    {"type": "PLANNER_RESPONSE", "step_index": 1, "tool_calls": [
                        {"name": "edit_file", "args": {"Path": str(ledger)}}, {"name": "read_file", "id": "r"}]},
                    {"type": "GENERIC", "step_index": 2, "id": "r", "status": read_status}]
                if write_status:
                    steps.append({"type": "GENERIC", "step_index": 3, "status": write_status})
                write_transcript(tr, steps)
                success = write_status == "DONE"
                info = common.parse_transcript(tr, active_ledger=ledger)
                with self.subTest(check="count"):
                    self.assertEqual(info["ledger_write_count"], int(success))
                    self.assertEqual(info["current_turn_has_ledger_write"], success)
                with self.subTest(check="stop"):
                    self.assertEqual(self._stop(p).get("decision"), None if success else "continue")
                    self.assertEqual(self._stop(p), {})
                atomic_write_text(ledger, "Self revision" if success else "Manual revision")
                result = process_hook(dict(p, invocationNum=1))
                if success:
                    self.assertEqual(result, {})
                else:
                    self.assertIn("Manual revision", self._assert_valid_injection(result))
                atomic_write_text(ledger, "Subsequent external change")
                self.assertIn("triggers=changed", self._assert_valid_injection(process_hook(dict(p, invocationNum=2))))

    def test_anonymous_pairing_respects_batch_window_exact_matches_and_ambiguity(self):
        _, ledger, tr = self._session("batch-window")
        write = {"name": "edit_file", "args": {"Path": str(ledger)}}
        named = {"name": "read_file", "id": "r"}
        other = {"name": "read_file"}
        named_result = {"type": "GENERIC", "step_index": 11, "status": "DONE", "tool_call_id": "r"}
        result = {"type": "GENERIC", "step_index": 12, "status": "DONE"}
        for label, calls, results, expected in (
            ("outside", [write, named], [named_result, dict(result, step_index=13)], 0),
            ("another-batch", [write, named], [named_result, {"type": "PLANNER_RESPONSE", "step_index": 13,
              "tool_calls": [other]}, dict(result, step_index=14)], 0),
            ("ambiguous", [write, named, other], [named_result, result], 0),
            ("exact-first", [write, named, other], [named_result, result, dict(result, step_index=13, status="ERROR")], 1),
            ("exact-read", [write, named, other], [named_result, dict(result, step_index=13)], 0),
            ("stray-id", [write, named], [dict(named_result, tool_call_id="stray"), result], 0),
            ("failed-remainder", [write, named], [named_result, dict(result, error="denied")], 0),
            ("no-generic", [write, named], [], 0),
        ):
            with self.subTest(label=label):
                plan = {"type": "PLANNER_RESPONSE", "step_index": 10, "tool_calls": calls}
                write_transcript(tr, build_linear_steps(1) + [plan] + results)
                self.assertEqual(common.parse_transcript(tr, active_ledger=ledger)["ledger_write_count"], expected)
        plan = {"type": "PLANNER_RESPONSE", "step_index": 10, "tool_calls": [write, named]}
        write_transcript(tr, build_linear_steps(1) + [result, plan, named_result])
        self.assertEqual(common.parse_transcript(tr, active_ledger=ledger)["ledger_write_count"], 0)

    def test_two_visible_receipts_two_posts_then_unposted_write(self):
        p, ledger, tr = self._session("visible", body="Baseline")
        process_hook(p)
        write = {"name": "edit_file", "args": {"Path": str(ledger)}}
        steps = build_linear_steps(1) + [
            {"type": "PLANNER_RESPONSE", "step_index": 1, "tool_calls": [write, write]},
            {"type": "GENERIC", "step_index": 2, "status": "DONE"},
            {"type": "GENERIC", "step_index": 3, "status": "DONE"}]
        write_transcript(tr, steps)
        self.assertEqual(common.parse_transcript(tr)["ledger_write_count"], 2)
        for i in (1, 2):
            atomic_write_text(ledger, f"Posted {i}")
            self._post(p, ledger)
        self.assertEqual(process_hook(dict(p, invocationNum=1)), {})
        with self.subTest(check="no-overshoot"):
            state = common.load_state(self.data_dir, "visible")
            self.assertEqual(state["observed_write_count"], 2)
            self.assertEqual((state["post_write_count"], state["fallback_write_count"]), (2, 0))
        steps.extend([{"type": "PLANNER_RESPONSE", "step_index": 4, "tool_calls": [write]},
                      {"type": "GENERIC", "step_index": 5, "status": "DONE"}])
        write_transcript(tr, steps)
        atomic_write_text(ledger, "Third, transcript only")
        self.assertEqual(process_hook(dict(p, invocationNum=2)), {})
        state = common.load_state(self.data_dir, "visible")
        self.assertEqual((state["post_write_count"], state["fallback_write_count"]), (2, 1))
        self.assertEqual(state["observed_write_count"], 3)
        atomic_write_text(ledger, "Manual edit")
        self.assertIn("Manual edit", self._assert_valid_injection(process_hook(dict(p, invocationNum=3))))

    def test_legacy_observed_count_and_multiple_fallbacks_reset_each_turn(self):
        p, ledger, tr = self._session("legacy-count", body="Baseline")
        process_hook(p)
        state = common.load_state(self.data_dir, "legacy-count")
        state.pop("post_write_count", None)
        state.pop("fallback_write_count", None)
        state.update(observed_write_turn=1, observed_write_count=1)
        common.save_state(self.data_dir, "legacy-count", state)
        write = {"name": "write_file", "args": {"Path": str(ledger)}}
        plan = {"type": "PLANNER_RESPONSE", "step_index": 1, "tool_calls": [write]}
        steps = build_linear_steps(1) + [plan, {"type": "GENERIC", "step_index": 2, "status": "DONE"}]
        write_transcript(tr, steps)
        atomic_write_text(ledger, "Manual after migration")
        self.assertIn("Manual after migration", self._assert_valid_injection(process_hook(dict(p, invocationNum=1))))
        steps.extend([dict(plan, step_index=3, tool_calls=[write, write]),
                      {"type": "GENERIC", "step_index": 4, "status": "DONE"},
                      {"type": "GENERIC", "step_index": 5, "status": "DONE"}])
        write_transcript(tr, steps)
        atomic_write_text(ledger, "Two unposted edits")
        self.assertEqual(process_hook(dict(p, invocationNum=2)), {})
        self.assertEqual(process_hook(dict(p, invocationNum=3)), {})
        state = common.load_state(self.data_dir, "legacy-count")
        self.assertEqual(state["observed_write_count"], 3)
        self.assertEqual(state.get("post_write_count", 0) + state.get("fallback_write_count", 0), 3)
        write_transcript(tr, steps + [{"type": "USER_INPUT", "step_index": 6, "content": "Next"}])
        self._post(p, ledger)
        state = common.load_state(self.data_dir, "legacy-count")
        self.assertEqual((state["observed_write_turn"], state["observed_write_count"]), (2, 1))
        self.assertEqual((state["post_write_count"], state["fallback_write_count"]), (1, 0))

    def test_pending_plan_and_reordered_call_id_do_not_hide_manual_edit(self):
        for alias in ("call_id", "callId", "tool_call_id", "toolCallId", "id"):
            with self.subTest(alias=alias):
                p, ledger, tr = self._session("pending-" + alias, prompt="更正，改为周五", body="old")
                process_hook(p)
                plan = {"type": "PLANNER_RESPONSE", "step_index": 1, "status": "DONE", "tool_calls": [
                    {alias: "w", "name": "edit_file", "args": {"Path": str(ledger)}},
                    {alias: "r", "name": "read_file"}]}
                steps = build_linear_steps(1) + [plan]
                write_transcript(tr, steps)
                self.assertEqual(common.parse_transcript(tr, ledger)["ledger_write_count"], 0)
                self.assertEqual(self._stop(p).get("decision"), "continue")
                atomic_write_text(ledger, "manual edit")
                msg = self._assert_valid_injection(process_hook(dict(p, invocationNum=1)))
                self.assertIn("manual edit", msg)
                for status, count in (("ERROR", 0), ("DONE", 1)):
                    write_transcript(tr, steps + [
                        {"type": "GENERIC", "step_index": 2, alias: "r", "status": "DONE"},
                        {"type": "GENERIC", "step_index": 3, alias: "w", "status": status}])
                    self.assertEqual(common.parse_transcript(tr, ledger)["ledger_write_count"], count)

    def test_negative_post_result_does_not_record_a_write(self):
        p, ledger, _ = self._session("failed-post", prompt="更正，改为周五", body="old")
        process_hook(p)
        for fields in ({"status": "ERROR"}, {"toolResult": {"status": "FAILED"}},
                       {"toolResult": {"error": "denied"}}, {"success": False}, {"isError": True}):
            self._post(p, ledger, **fields)
        self.assertNotIn("last_self_write_turn", common.load_state(self.data_dir, "failed-post"))
        self.assertEqual(self._stop(p).get("decision"), "continue")

    def test_cross_chat_requires_resume_intent_and_matching_topic(self):
        self._set_user_config({"activation_mode": "eager"})
        p, _, _ = self._session("private-source", body="ALFA_ONLY 青石图标")
        process_hook(p)
        for n, prompt in enumerate(("有没有上次对话？", "不要继续上次", "继续上次的预算",
                                    "do not resume the previous chat", "previous chat", "继续上次的Beta")):
            q, _, _ = self._session("reject-" + str(n), prompt=prompt)
            self.assertNotIn("ALFA_ONLY", self._assert_valid_injection(process_hook(q)))
        for n, prompt in enumerate(("继续上次", "继续上次对话中的青石图标", "resume the previous chat")):
            q, _, _ = self._session("resume-" + str(n), prompt=prompt)
            self.assertIn("ALFA_ONLY", self._assert_valid_injection(process_hook(q)))

    def test_named_preference_correction_overwrites_only_an_existing_key(self):
        for n, prompt in enumerate(("更正：标题=不可持久化", "记住：配色=浅蓝", "更正：配色=绛红")):
            p, _, _ = self._session("pref-" + str(n), prompt=prompt)
            msg = self._assert_valid_injection(process_hook(p))
            self.assertEqual("preference_saved" in msg, n > 0)
        p, _, _ = self._session("pref-reader", prompt="配色如何设置？")
        msg = self._assert_valid_injection(process_hook(p))
        self.assertIn("绛红", msg)
        self.assertNotIn("浅蓝", msg)
        self.assertNotIn("不可持久化", msg)
        self.assertEqual(self._cli("status", "--workspace", self.workspace)["workspace_l2_count"], 1)

    def test_preference_history_after_checkpoint_does_not_revive_old_value(self):
        p, _, tr = self._session("pref-history", prompt="记住：配色=浅蓝")
        process_hook(p)
        steps = [{"type": "USER_INPUT", "step_index": 0, "content": p["lastUserInput"]}]
        for index, text in enumerate(("更正：配色=绛红", "继续核对配色"), 1):
            steps.append({"type": "USER_INPUT", "step_index": index, "content": text})
            if index == 2:
                steps.append({"type": "CHECKPOINT", "step_index": 3})
            write_transcript(tr, steps)
            msg = self._assert_valid_injection(process_hook(dict(p, lastUserInput=text)))
            self.assertIn("绛红", msg)
            self.assertNotIn("浅蓝", msg)

    def test_protected_source_and_secondary_workspace_stay_local(self):
        private = self.root / "private"
        atomic_write_text(private / ".codex-bridge-local-only", "")
        source = private / "notes" / "sample.md"
        atomic_write_text(source, "PLAIN_LOCAL_TEXT")
        for cmd, field in (("promote", "--source"), ("memory-save", "--body-file")):
            self._cli(cmd, field, source, "--workspace", self.workspace, "--name", "copy", code=2)
        p, ledger, _ = self._session("secondary", prompt="记住：配色=海蓝")
        p["workspacePaths"].append(str(private))
        self.assertIn("local-only", self._assert_valid_injection(process_hook(p)))
        self.assertFalse(ledger.exists())
        self.assertEqual(self._guard_decision(p, ledger, "plain"), "deny")
        self.assertEqual(self._stop(p), {})
        self.assertEqual(self._cli("status", "--workspace", self.workspace)["workspace_l2_count"], 0)

    def test_named_receipt_survives_intervening_checkpoint(self):
        _, ledger, tr = self._session("id-checkpoint")
        write = {"id": "w1", "name": "edit_file", "args": {"Path": str(ledger)}}
        steps = build_linear_steps(1) + [
            {"type": "PLANNER_RESPONSE", "step_index": 1, "tool_calls": [write]},
            {"type": "CHECKPOINT", "step_index": 2},
            {"type": "GENERIC", "step_index": 3, "tool_call_id": "w1", "status": "DONE"},
        ]
        write_transcript(tr, steps)
        info = common.parse_transcript(tr, active_ledger=ledger)
        self.assertEqual(info["ledger_write_count"], 1)
        self.assertTrue(info["current_turn_has_ledger_write"])


if __name__ == "__main__":
    unittest.main()
