"""How this project checks itself, and running that check until it passes.

Reported with a screenshot: after building three connectors the planner ran `python -m pytest`
(exit 127: no `python`) and `python3 -m pytest` (exit 1: pytest isn't installed globally), then
finished with "I recommend manually verifying". That project runs its tests with `uv run pytest`;
nothing told the model, and nothing made sure the work was actually checked ("I think we need loop
engineering to ensure that the tasks are completed").

`detect(root)` reads the project's own files (in the folder and one level down, since a project is
often a cloned repo inside the folder) and returns the command that runs its tests. `failure_kind`
tells a check that *ran and failed* (fix the code) from one that *couldn't run* (a missing tool:
fixing code won't help, say so). The verify-and-fix loop itself lives in `serve._verify_and_fix`.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from wednesday.config import PRIVATE_DIRS

MAX_FIX_ROUNDS = 3
_SKIP = {".git", "node_modules", ".venv", "venv", "__pycache__", *PRIVATE_DIRS, "dist", "build", "target"}


def _python(folder: Path) -> str | None:
    if not any((folder / n).is_file() for n in ("pyproject.toml", "setup.py", "setup.cfg", "pytest.ini", "tox.ini")):
        return None
    has_tests = (folder / "tests").is_dir() or (folder / "test").is_dir() or any(folder.glob("test_*.py"))
    if not has_tests:
        return None
    if (folder / "uv.lock").is_file():
        return "uv run pytest -q"
    if (folder / "poetry.lock").is_file():
        return "poetry run pytest -q"
    if (folder / ".venv" / "bin" / "python").is_file():
        return ".venv/bin/python -m pytest -q"
    return "python3 -m pytest -q"


def _node(folder: Path) -> str | None:
    pkg = folder / "package.json"
    if not pkg.is_file():
        return None
    try:
        test = (json.loads(pkg.read_text()).get("scripts") or {}).get("test") or ""
    except (OSError, ValueError):
        return None
    if not test or "no test specified" in test:
        return None
    if (folder / "pnpm-lock.yaml").is_file():
        return "pnpm test"
    if (folder / "yarn.lock").is_file():
        return "yarn test"
    return "npm test"


def _other(folder: Path) -> str | None:
    if (folder / "Cargo.toml").is_file():
        return "cargo test"
    if (folder / "go.mod").is_file():
        return "go test ./..."
    return None


def detect(root: Path) -> str | None:
    """The command that runs this project's tests, run from the project folder (with `cd sub &&`
    when the project is one folder down), or None when there's nothing recognisable to run."""
    root = Path(root)
    folders = [root]
    try:
        folders += sorted(p for p in root.iterdir() if p.is_dir() and p.name not in _SKIP and not p.name.startswith("."))[:20]
    except OSError:
        return None
    for folder in folders:
        for find in (_python, _node, _other):
            if command := find(folder):
                return command if folder == root else f"cd {_quote(folder.name)} && {command}"
    return None


def _quote(name: str) -> str:
    return name if re.fullmatch(r"[\w.-]+", name) else "'" + name.replace("'", "'\\''") + "'"


_CANT_RUN = re.compile(
    r"exit code 127|command not found|not recognized as an internal|No module named pytest|No module named '?pytest|"
    r"No such file or directory: '?(?:uv|npm|pnpm|yarn|cargo|go|poetry)|Missing script: \"?test|ENOENT",
    re.I,
)


def exit_code(result: str) -> int | None:
    m = re.match(r"exit code (-?\d+)", result or "")
    return int(m.group(1)) if m else None


def failure_kind(result: str) -> str:
    """"passed", "declined", "cant_run" (a missing tool or test runner: changing the code won't
    help) or "failed" (the checks ran and something is wrong)."""
    if (result or "").startswith("The user declined"):
        return "declined"
    if exit_code(result) == 0:
        return "passed"
    if _CANT_RUN.search(result or "") or (result or "").startswith("Command timed out"):
        return "cant_run"
    return "failed"


def tail(result: str, chars: int = 2500) -> str:
    text = (result or "").strip()
    return text if len(text) <= chars else "[...]\n" + text[-chars:]
