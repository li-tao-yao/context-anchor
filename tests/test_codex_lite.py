"""The optional Codex hook must be project-local, bounded and read-only."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "adapters" / "codex"))
import anchor_lite as lite


class CodexLiteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "测试 目录"
        self.folder = self.root / ".engramory-memory"
        self.folder.mkdir(parents=True)
        self.index = self.folder / "MEMORY.md"
        self.index.write_text("- [图版](figure.md) — never copy me\n", encoding="utf8")
        (self.folder / "figure.md").write_text("do not export", encoding="utf8")
        self.event = dict(cwd=str(self.root), hook_event_name="UserPromptSubmit", prompt="继续上次的图版")

    def test_generated_command_with_spaces(self):
        cfg = lite.configuration(self.root)
        cmd = cfg["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
        result = subprocess.run(cmd, cwd=self.root, shell=os.name != "nt", input=json.dumps(self.event).encode(),
                                capture_output=True, check=True)
        output = json.loads(result.stdout)["hookSpecificOutput"]
        self.assertEqual(output["hookEventName"], "UserPromptSubmit")
        self.assertIn("figure.md", output["additionalContext"])
        self.assertNotIn("copy me", output["additionalContext"])
        self.assertNotIn("do not export", output["additionalContext"])
        self.assertEqual(len(list(self.folder.iterdir())), 2)

    def test_other_directory_or_event_is_silent(self):
        for change in ({"cwd": str(self.root.parent)}, {"hook_event_name": "Stop"},
                       {"prompt": "你好"}, {"prompt": "继续上次，但不要读记忆"}, {"prompt": "翻译：继续上次"}):
            self.assertEqual(lite.context(dict(self.event, **change), self.root), {})
        (self.root / ".codex-bridge-local-only").touch()
        self.assertEqual(lite.context(self.event, self.root), {})

    def test_no_archives_escapes_or_remote_targets(self):
        self.index.write_text("- [图版](../foo.md)\n- [图版](archive/bar.md)\n"
                              "- [图版](https://example.org/x)\n", encoding="utf8")
        msg = lite.context(self.event, self.root)["hookSpecificOutput"]["additionalContext"]
        for value in ("foo", "bar", "example.org"):
            self.assertNotIn(value, msg)

    def test_no_index_or_oversize_input(self):
        self.assertEqual(lite.context(dict(self.event, prompt="继续上次" + "a"*2000), self.root), {})
        self.index.write_bytes(b"x" * (lite.LIMIT+1))
        self.assertEqual(lite.context(self.event, self.root), {})
        self.index.rename(self.folder / "elsewhere.md")
        self.assertEqual(lite.context(self.event, self.root), {})
