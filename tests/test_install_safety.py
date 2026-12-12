"""Exercise both installers against temporary synthetic destinations."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


class InstallerSafety(unittest.TestCase):
    def check_installer(self, prefix, uninstall, force=()):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "installed plugin"
            def invoke(*flags, ok=True):
                proc = subprocess.run([*prefix, target.as_posix(), *flags], capture_output=True)
                self.assertEqual(proc.returncode == 0, ok, proc.stderr.decode(errors="replace"))

            target.mkdir()
            note = target / "personal.md"
            note.write_text("keep")
            invoke(*force, ok=False)
            invoke(uninstall, ok=False)
            self.assertEqual(note.read_text(), "keep")
            target = Path(td) / "separate install"
            invoke()
            note = target / "scripts" / "personal.md"
            note.write_text("keep")
            invoke(*force)
            self.assertEqual(note.read_text(), "keep")
            self.assertTrue((target / "scripts" / "common.py").is_file())
            invoke(uninstall)
            self.assertFalse((target / "plugin.json").exists())
            self.assertFalse((target / "scripts" / "common.py").exists())
            self.assertEqual(note.read_text(), "keep")

    def test_powershell(self):
        shell = shutil.which("pwsh")
        if not shell:
            self.skipTest("PowerShell is unavailable")
        self.check_installer([shell, "-NoProfile", "-File", str(SCRIPTS / "install.ps1"),
                              "-TargetDir"], "-Uninstall", ["-Force"])

    def test_bash(self):
        shell = shutil.which("bash")
        if os.name == "nt":
            git = shutil.which("git")
            bash = Path(git).resolve().parents[1] / "bin" / "bash.exe" if git else None
            shell = str(bash) if bash and bash.is_file() else None
        if not shell:
            self.skipTest("Bash is unavailable")
        self.check_installer([shell, (SCRIPTS / "install.sh").as_posix(), "--target"], "--uninstall")
