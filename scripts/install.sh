#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
TARGET_DIR="${HOME}/.gemini/config/plugins/context-anchor"
UNINSTALL=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --uninstall)
      UNINSTALL=1
      shift
      ;;
    --target)
      TARGET_DIR="$2"
      shift 2
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 1
      ;;
  esac
done

PYTHON_CMD=""
for candidate in python python3; do
  if command -v "$candidate" >/dev/null 2>&1 &&
     "$candidate" -I -B -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then
    PYTHON_CMD="$candidate"
    break
  fi
done
if [[ -z "$PYTHON_CMD" ]]; then
  echo "Python 3.9 or later is required." >&2
  exit 1
fi

# Validate the complete package and destination before touching any files.
"$PYTHON_CMD" -I -B - "$REPO_ROOT" "$TARGET_DIR" "$UNINSTALL" "$PYTHON_CMD" <<'PY'
import json
import shutil
import stat
import sys
from pathlib import Path

root = Path(sys.argv[1]).resolve()
if not sys.argv[2].strip():
    sys.exit("Specify a dedicated destination folder.")
target = Path(sys.argv[2]).expanduser().absolute()
uninstall = sys.argv[3] == "1"
python = sys.argv[4]
files = (
    "plugin.json", "hooks.json", "config.default.json", "LICENSE", "README.md", "README_EN.md",
    "assets/logo.svg", "rules/AGENTS.md", "skills/context-anchor/SKILL.md",
    "scripts/common.py", "scripts/recall.py", "scripts/continuity.py", "scripts/pre_invocation.py",
    "scripts/post_tool_use.py", "scripts/stop_hook.py", "scripts/ledger_sync.py", "scripts/ledger_tool.py",
    "scripts/install.ps1", "scripts/install.sh",
)


def validate(path, directory):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or (directory and not stat.S_ISDIR(info.st_mode))
            or (not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink > 1))):
        sys.exit(f"Unsafe installation path: {path}")


for directory in (*reversed(target.parents), target):
    validate(directory, True)
target = target.resolve()
if (target in {Path(target.anchor), Path.home().resolve(), root}
        or root in target.parents or target in root.parents):
    sys.exit("Choose a dedicated plugin directory outside the source tree.")
folders = {target / parent for name in files for parent in Path(name).parents}
for folder in folders:
    validate(folder, True)
for name in files:
    validate(target / name, False)
    src = root / name
    if not uninstall and (not src.is_file() or src.resolve() != src):
        sys.exit(f"Missing or unsafe package file: {src}")

if target.exists() and any(target.iterdir()):
    manifest = target / "plugin.json"
    if ((target / ".git").exists() or not (target / "scripts/common.py").is_file()
            or not manifest.is_file()
            or json.loads(manifest.read_text(encoding="utf-8-sig")).get("name") != "context-anchor"):
        sys.exit(f"Refusing to modify an unrelated directory: {target}")
elif uninstall:
    sys.exit(0)

if uninstall:
    for name in reversed(files):
        (target / name).unlink(missing_ok=True)
    for folder in sorted(folders, key=lambda p: len(p.parts), reverse=True):
        if folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()
    print(f"Removed managed files at {target}. External plugin state was preserved.")
else:
    for name in files:
        dst = target / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / name, dst)
        if name.endswith((".py", ".sh")):
            dst.chmod(dst.stat().st_mode | stat.S_IXUSR)
    if python == "python3":
        hooks = target / "hooks.json"
        data = json.loads(hooks.read_text(encoding="utf-8"))
        for handlers in data["context-anchor"].values():
            for group in handlers:
                for handler in group.get("hooks", [group]):
                    command = handler["command"]
                    if command.startswith("python ./scripts/"):
                        handler["command"] = "python3" + command[len("python"):]
        with hooks.open("w", encoding="utf-8", newline="\n") as stream:
            json.dump(data, stream, indent=2)
            stream.write("\n")
    print(f"Installed Context Anchor plugin to: {target}")
PY
