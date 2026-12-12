"""Exercise host callback ordering across independent PreInvocation processes."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
REQUESTS = ("比较选项", "核对方向", "采用第二项", "记住：配色=松绿", "记住：字体=等线")
PREFERENCES = (("配色", "松绿"), ("字体", "等线"))


class HostOrder(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.workspace = self.home / "project"
        self.workspace.mkdir()
        self.data = self.home / "data"

    def invoke(self, cid, rows, live, steps, invocation):
        folder = self.home / "brain" / cid
        folder.mkdir(parents=True, exist_ok=True)
        transcript = folder / "transcript.jsonl"
        with transcript.open("w", encoding="utf-8") as stream:
            for index, text in enumerate(rows):
                row = {"step_index": index, "type": "USER_INPUT", "content": text}
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
        payload = {
            "conversationId": cid,
            "workspacePaths": [str(self.workspace)],
            "artifactDirectoryPath": str(folder),
            "transcriptPath": str(transcript),
            "lastUserInput": live,
            "initialNumSteps": steps,
            "invocationNum": invocation,
        }
        result = subprocess.run(
            [sys.executable, "-B", "scripts/pre_invocation.py"],
            cwd=ROOT,
            env=dict(os.environ, CONTEXT_ANCHOR_DATA_DIR=str(self.data), CONTEXT_ANCHOR_DEBUG="1"),
            input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", errors="replace"))
        self.assertFalse((self.data / "debug.log").exists(), "Hook logged an exception")
        output = json.loads(result.stdout.decode("utf-8"))
        self.assertIsInstance(output, dict)
        message = output["injectSteps"][0]["systemMessage"]["systemMessage"] if output else ""
        self.assertIsInstance(message, str)
        path = self.data / "conversations" / f"{cid}.json"
        return message, json.loads(path.read_text(encoding="utf-8"))

    def assert_cards(self, expected):
        cards = []
        for path in self.data.glob("workspaces/*/memories/*.md"):
            self.assertTrue(path.name.startswith("preference-"))
            header, body = path.read_text(encoding="utf-8").split("\n---\n", 1)
            fields = dict(line.split(": ", 1) for line in header.splitlines() if ": " in line)
            self.assertEqual(fields["type"], "feedback")
            self.assertEqual(body.strip().splitlines()[0], fields["summary"])
            cards.append((fields["title"], fields["summary"]))
        self.assertCountEqual(cards, expected)

    def check_order(self, interleaved):
        # Only the interleaved host flushes row four as request five arrives.
        flushed = 4 if interleaved else 3
        # Transcript rows, live turn, invocation, pending turns, transcript high, saves.
        events = [
            (3, 3, 0, 0, 3, 0),
            (3, 4, 0, 1, 3, 1),
            (flushed, 5, 0, 5 - flushed, flushed, 1),
            (5, 5, 1, 0, 5, 0),
            (5, 5, 2, 0, 5, 0),
            (0, 5, 1, 0, 5, 0),
            (3, 5, 1, 0, 5, 0),
            (4, 5, 1, 0, 5, 0),
            (5, 5, 1, 0, 5, 0),
        ]
        for index, (rows, turn, invocation, pending, high, saves) in enumerate(events):
            with self.subTest(event=index, rows=rows, turn=turn, invocation=invocation):
                message, state = self.invoke(
                    "writer", REQUESTS[:rows], REQUESTS[turn - 1], turn, invocation
                )
                self.assertEqual(message.count("preference_saved"), saves)
                self.assertEqual(state["fallback_turns"], turn)
                self.assertEqual(state["pending_turns"], pending)
                self.assertEqual(state["transcript_high"], high)
                self.assertEqual(state.get("saved_preference_turn"), turn if turn >= 4 else None)
                self.assert_cards(PREFERENCES[:turn - 3])

        prompt = "核对工作区设置"
        message, state = self.invoke("reader", [prompt], prompt, 1, 0)
        self.assertNotIn("preference_saved", message)
        self.assertEqual(state["fallback_turns"], 1)
        self.assertEqual(state["pending_turns"], 0)
        self.assertEqual(state["transcript_high"], 1)
        self.assertIsNone(state.get("saved_preference_turn"))
        for title, value in PREFERENCES:
            self.assertIn(f"{title} · {value}", message)
        self.assert_cards(PREFERENCES)

    def test_two_pending_requests_then_batch_catchup_and_rollback(self):
        self.check_order(interleaved=False)

    def test_fourth_row_arrives_with_fifth_request_then_rollback(self):
        self.check_order(interleaved=True)
