"""Defines the tools exposed to the frontier orchestrator model, and dispatches
each tool call to the best-fitting local model via the matching backend.
"""

from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass
from collections.abc import Callable
from pathlib import Path

from wednesday import keyguard
from wednesday import brief, config, delegate_target, provider_check, spend, verify, web
from wednesday.cli_transport import _extract_json
from wednesday.workspace import Workspace, WorkspaceError
from wednesday.backends import BACKENDS
from wednesday.backends.cloud import CloudImageBackend, CloudImageCliBackend, CloudProviderNotConfigured
from wednesday.backends.ollama import (
    resident_models,
    MAX_OUTPUT_TOKENS,
    MIN_NUM_CTX,
    LocalModelOutOfMemory,
    LocalPromptTooLarge,
    max_context,
    prompt_budget,
)
from wednesday.catalog import ModelEntry, NoFittingModelError, best_match, candidates, context_limit, load_catalog, share_text_model
from wednesday.hardware import HardwareProfile

# Called right before a subtask is handed to a local model, so callers (the
# CLI) can show the user what's actually doing the work and why.
DelegateCallback = Callable[[str, ModelEntry], None]


class DownloadDeclined(RuntimeError):
    """The user said no to downloading a model; never retried automatically."""


@dataclass
class ActivityHooks:
    """Optional callbacks so a caller can show a run's activity live. Every
    field is optional; without them a run is silent until it returns.
    """

    # before each frontier turn, with the 1-based round number
    on_frontier: Callable[[int], None] | None = None
    # (modality, entry) right before a subtask goes to a local model
    on_delegate: DelegateCallback | None = None
    # each chunk of local-model output, as it's generated
    on_token: Callable[[str], None] | None = None
    # (modality, entry, tokens, seconds) when a local model finishes a subtask
    on_done: Callable[[str, ModelEntry, int, float], None] | None = None
    # (model name, raw Ollama pull event) if a model has to be downloaded first
    on_pull: Callable[[str, dict], None] | None = None
    # (tool name, one-line summary) when the orchestrator uses a tool that
    # isn't a delegation: reading files, searching, running a command, the web
    on_tool: Callable[[str, str], None] | None = None
    # (tool name, short result) after it ran, e.g. "Read 120 lines" or a
    # command's last output lines
    on_tool_result: Callable[[str, str], None] | None = None
    # (list of {"content", "status"}) when the orchestrator updates its plan
    on_todos: Callable[[list[dict]], None] | None = None
    # each piece of the orchestrator's own answer text, as it's written
    on_answer_text: Callable[[str], None] | None = None
    # notes the user added while the task runs (/tell), fetched each step
    poll_notes: Callable[[], list[str]] | None = None
    # the account hit a usage limit: return "retry" to try again (after
    # waiting), ("switch", model, provider) to carry on with another
    # orchestrator, or None to give up. Without this hook the run fails.
    on_limit: Callable[[Exception], object] | None = None


# Modality -> tool name + description. Each delegate tool takes
# `instructions` and an optional `path`: with a path, the local model writes
# that file (the dispatcher saves its output after the user approves the
# diff), so generated code never has to pass through the frontier model.
TASK_MODALITIES = {
    "coding": {
        "tool_name": "delegate_coding_task",
        "description": (
            "Have a local coding model write code. Give `path` to create or rewrite that file "
            "with its output (the current file content is sent to it automatically), or omit "
            "it to just get code back."
        ),
    },
    "docs": {
        "tool_name": "delegate_docs_task",
        "description": "Have a local model write documentation. Give `path` (e.g. README.md) to write it to that file.",
    },
    "general": {
        "tool_name": "delegate_general_task",
        "description": "Have a local model do a general text task. Give `path` to write the result to a file.",
    },
}


# Not a text delegation: the image model (a paid cloud one the user chose in
# advanced mode -- there's no local image backend yet) returns a picture, not
# text, and it's saved as a binary file. Offered to the orchestrator only when
# such a model is chosen (build_tool_schemas), so it never calls a tool that
# can't run.
IMAGE_TOOL = "generate_image"
IMAGE_TOOL_DESCRIPTION = (
    "Generate an image with the image model the user chose, and save it to `path` "
    "(e.g. assets/hero.png). Describe the picture in `instructions`. Each image costs money or uses "
    "the user's plan allowance, so only generate what the task needs."
)
_image_backend = CloudImageBackend()  # module-level so tests can stand in for the provider
_image_cli_backend = CloudImageCliBackend()  # ...and for the CLI login route
_IMAGE_SUFFIXES = {"image/png": (".png",), "image/jpeg": (".jpg", ".jpeg"), "image/webp": (".webp",)}


def _params(required: list[str], **props: tuple[str, str]) -> dict:
    return {
        "type": "object",
        "properties": {name: {"type": typ, "description": desc} for name, (typ, desc) in props.items()},
        "required": required,
    }


# Tools the orchestrator runs itself (no local model involved), modeled on
# Claude Code's: Read, Glob, Grep, Edit, Bash, WebSearch, WebFetch, TodoWrite.
# Local models have no internet and no tools; the orchestrator researches and
# investigates, then puts what matters into each delegated instruction.
DIRECT_TOOLS = {
    "read_file": {
        "description": "Read a file in the project, with line numbers. Read before you change anything.",
        "parameters": _params(
            ["path"],
            path=("string", "Path relative to the project folder."),
            offset=("integer", "First line to read (default 1)."),
            limit=("integer", "How many lines (default and max 400)."),
        ),
    },
    "list_files": {
        "description": "List files in the project (skips .git, node_modules, virtualenvs).",
        "parameters": _params(
            [],
            path=("string", "Folder to list, relative to the project (default: whole project)."),
            pattern=("string", "Optional glob such as '*.py' or 'src/**/*.ts'."),
        ),
    },
    "search": {
        "description": "Search file contents with a regular expression, like grep. Returns path:line: text.",
        "parameters": _params(
            ["pattern"],
            pattern=("string", "Python regular expression."),
            path=("string", "File or folder to search (default: whole project)."),
            glob=("string", "Only files whose name matches, e.g. '*.py'."),
        ),
    },
    "edit_file": {
        "description": (
            "Replace one exact, unique snippet in a file. Only for small fix-ups (a few lines) -- "
            "new files and real code changes go to delegate_coding_task with a path. The user approves the diff."
        ),
        "parameters": _params(
            ["path", "old_string", "new_string"],
            path=("string", "File to edit."),
            old_string=("string", "Exact text to replace, copied from read_file (without line numbers)."),
            new_string=("string", "Replacement text."),
        ),
    },
    "make_dir": {
        "description": "Create a folder (and any missing parents) in the project. The user approves it.",
        "parameters": _params(["path"], path=("string", "Folder to create, relative to the project.")),
    },
    "move_path": {
        "description": "Move or rename a file or folder inside the project. The user approves it.",
        "parameters": _params(
            ["source", "destination"],
            source=("string", "Existing file or folder."),
            destination=("string", "New path; must not exist yet."),
        ),
    },
    "delete_path": {
        "description": (
            "Delete a file or folder in the project. A non-empty folder needs recursive=true. "
            "The user sees exactly what will be removed and approves it."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File or folder to delete."},
                "recursive": {"type": "boolean", "description": "Required to delete a folder that has files in it."},
            },
            "required": ["path"],
        },
    },
    "run_command": {
        "description": (
            "Run a shell command in the project folder (git clone, tests, installs, builds). "
            "The user approves every command first. Output is returned (long output is cut)."
        ),
        "parameters": _params(
            ["command"],
            command=("string", "The shell command."),
            timeout=("integer", "Seconds before it's stopped (default 300)."),
        ),
    },
    "web_search": {
        "description": "Search the web. Returns titles, URLs and snippets; use fetch_url to read a page.",
        "parameters": _params(["query"], query=("string", "The search query.")),
    },
    "fetch_url": {
        "description": "Read a public web page as text.",
        "parameters": _params(["url"], url=("string", "Full http(s) URL.")),
    },
    "remember": {
        "description": (
            "Save a lasting fact for future sessions in this project (a user preference or correction, "
            "a project decision, a pointer to a resource). Reusing a name updates that memory."
        ),
        "parameters": _params(
            ["name", "content"],
            name=("string", "Short kebab-case name, e.g. prefers-pytest."),
            content=("string", "The fact, and why it matters."),
            description=("string", "One line summary."),
            type=("string", "user, feedback, project or reference."),
        ),
    },
    "forget": {
        "description": "Delete a saved memory that is wrong or no longer applies.",
        "parameters": _params(["name"], name=("string", "The memory's name.")),
    },
    "update_todos": {
        "description": (
            "Show the user your plan as a checklist, and keep it current as you work. "
            "Use it for any task with more than two steps."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "todos": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "content": {"type": "string"},
                            "status": {"type": "string", "enum": ["pending", "in_progress", "completed"]},
                        },
                        "required": ["content", "status"],
                    },
                }
            },
            "required": ["todos"],
        },
    },
}

# Context the dispatcher attaches for a local model (context_files), and how
# much of a written file the orchestrator is shown back.
MAX_CONTEXT_FILES = 8
MAX_CONTEXT_CHARS = 60_000
RESULT_PREVIEW_LINES = 12

# A model that ran out of memory at some window size is given half of it for
# a while (other apps may be holding memory); after this long, it's tried
# at its full size again.
SHRUNK_WINDOW_SECONDS = 15 * 60
_shrunk_windows: dict[str, tuple[int, float]] = {}  # model -> (window, when)


def _shrunk_window(name: str) -> int | None:
    found = _shrunk_windows.get(name)
    if found is None or time.monotonic() - found[1] > SHRUNK_WINDOW_SECONDS:
        _shrunk_windows.pop(name, None)
        return None
    return found[0]


# The orchestrator is the paid model: code is the local models' job. These
# stop it from writing code itself -- in edit_file, or pasted into a
# delegation's instructions (which also makes the local model a copy-typist).
MAX_EDIT_LINES = 12
# Code is written only by the coding models: the planner plans, breaks the work down, checks and reviews.
# edit_file on a source file and a shell command that writes into one are refused for the planner
# (WEDNESDAY_PLANNER_EDITS=on allows small edits again). Text files (config, .gitignore, notes) can
# still get a small edit_file fix-up.
PLANNER_EDITS_ENV = "WEDNESDAY_PLANNER_EDITS"
CODE_EXTENSIONS = (
    "py|pyi|js|mjs|cjs|jsx|ts|tsx|go|rs|java|kt|kts|swift|c|h|cc|cpp|cxx|hpp|cs|rb|php|scala|sh|bash|zsh|ps1|sql|"
    "html|htm|css|scss|sass|less|vue|svelte|lua|dart|r|m|mm|pl|ex|exs|erl|clj|hs|ml|zig|nim|sol"
)
_CODE_FILE = re.compile(rf"\.({CODE_EXTENSIONS})$", re.I)
_WRITES_CODE = re.compile(
    rf"(>>?|\btee\b(\s+-a)?)\s*['\"]?[^\s'\";&|]+\.({CODE_EXTENSIONS})\b"
    rf"|\b(sed|perl)\s+-\w*i\w*\b[^|;&]*\.({CODE_EXTENSIONS})\b"
    rf"|\b(cp|mv|install)\s+[^|;&]*\s[^\s|;&]+\.({CODE_EXTENSIONS})\s*($|[;&|])"
    rf"|open\([^)]*\.({CODE_EXTENSIONS})['\"][^)]*['\"][wa]",
    re.I,
)


def planner_may_edit_code() -> bool:
    return os.environ.get(PLANNER_EDITS_ENV, "").strip().lower() in ("on", "1", "true", "yes")


def _code_written_by(command: str) -> bool:
    return bool(_WRITES_CODE.search(command or ""))
MAX_CODE_LINES_IN_INSTRUCTIONS = 15
_FENCED = re.compile(r"```[^\n]*\n(.*?)```", re.S)

# A command that checks work: tests, linters, type checkers, builds. Shared
# with orchestrator.py's completion check, which imports it from here.
CHECK_COMMAND = re.compile(
    r"\b(test|tests|pytest|unittest|jest|vitest|mocha|spec|check|lint|ruff|flake8|pylint|mypy|pyright|tsc|eslint|"
    r"build|compile|cargo|go (?:vet|build|test)|make|gradle|mvn|dotnet)\b",
    re.I,
)


def _code_lines(text: str) -> int:
    return sum(len(block.strip("\n").splitlines()) for block in _FENCED.findall(text or ""))


# The fixed text wrapped around a delegated prompt (preface, notes).
PROMPT_OVERHEAD = 500


def _with_notes(result: str, notes: list[str]) -> str:
    """A delegation's result plus what the orchestrator should know about
    how it was produced (reference files cut or left out)."""
    return result + "\n\n[wednesday: " + "; ".join(notes) + ".]" if notes else result


# Modalities whose models are interchangeable in a pinch: all produce text.
TEXT_MODALITIES = ("coding", "docs", "general")

# kept for callers that only care about the web pair
WEB_TOOLS = {name: DIRECT_TOOLS[name] for name in ("web_search", "fetch_url")}


def _schema(name: str, description: str, parameters: dict) -> dict:
    return {"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}


def build_tool_schemas(
    hardware: HardwareProfile, catalog: list[ModelEntry] | None = None, installed: set[str] | None = None
) -> list[dict]:
    """OpenAI/LiteLLM-style tool schemas: a delegate tool for every modality
    with a fitting local model on this machine, plus the direct tools. A
    modality with no fitting catalog entry (hardware too limited) is left out
    entirely, rather than exposing a tool the frontier model could call only
    to get a NoFittingModelError back.
    """
    schemas = []
    for modality, meta in TASK_MODALITIES.items():
        if not candidates(modality, hardware, catalog, installed):
            continue
        schemas.append(
            _schema(
                meta["tool_name"],
                meta["description"],
                {
                    "type": "object",
                    "properties": {
                        "instructions": {
                            "type": "string",
                            "description": "What to build or answer, and the constraints. Describe it -- never write the code yourself.",
                        },
                        "path": {"type": "string", "description": "Optional file to write the result to, relative to the project."},
                        "context_files": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": (
                                "Project files the local model should see (e.g. an interface it must match, a module to "
                                "summarize). Wednesday gives them to it directly -- you don't need to read them first."
                            ),
                        },
                    },
                    "required": ["instructions"],
                },
            )
        )
    if delegate_target.get("image").is_cloud:
        schemas.append(
            _schema(
                IMAGE_TOOL,
                IMAGE_TOOL_DESCRIPTION,
                _params(
                    ["instructions", "path"],
                    instructions=("string", "What the image should show: subject, style, colours, composition."),
                    path=("string", "Where to save it, relative to the project, e.g. assets/hero.png."),
                ),
            )
        )
    for name, meta in DIRECT_TOOLS.items():
        schemas.append(_schema(name, meta["description"], meta["parameters"]))
    from wednesday import computer

    if computer.enabled():  # switched on by the user (/control on); every input is still reviewed
        for name, meta in computer.TOOLS.items():
            schemas.append(_schema(name, meta["description"], meta["parameters"]))
    return schemas


_FENCE_LINE = re.compile(r"^\s*```[^`]*$")


def _extract_file_content(text: str) -> str | None:
    """A model asked for a whole file still tends to wrap it in a code fence
    and add a sentence around it; keep only the file.

    A reply that opens with a fence is the file, from that fence to the LAST
    fence line: a Markdown file has fences of its own, and matching the first
    closing fence kept only its opening paragraph (a README cut down to its
    title). Otherwise the longest fenced block wins. None when the reply
    opens a fence and never closes it -- the output was cut off, and writing
    it would save half a file.
    """
    lines = text.strip("\n").splitlines()
    if lines and _FENCE_LINE.match(lines[0]):
        closing = [i for i in range(1, len(lines)) if lines[i].strip() == "```"]
        if not closing:
            return None
        body = lines[1 : closing[-1]]
        return "\n".join(body).rstrip("\n") + "\n"
    blocks = re.findall(r"```[^\n`]*\n(.*?)```", text, flags=re.DOTALL)
    if blocks:
        return max(blocks, key=len).rstrip("\n") + "\n"
    return text.strip("\n") + "\n"


def _cut_off_warning(modality: str) -> str:
    return (
        f"[WARNING: the local {modality} model's output hit its {MAX_OUTPUT_TOKENS}-token limit and was cut off "
        "mid-way. Split the work into smaller pieces (one function, class or section per call) rather than retrying it whole.]"
    )


# Modality -> most recent delegation's (path, instructions), so a
# re-delegation of the same file can carry its previous attempt and the
# failure forward, instead of the local model starting from nothing again.
_PREFACES = {
    "coding": "You are a focused coding assistant working in an existing project. Produce working code for this task.",
    "docs": "You are a technical writer working in an existing project. Write clear documentation for this task.",
    "general": "You are helping with an existing software project.",
}
# Keeps a local model inside the project instead of guessing.
LOCAL_RULES = (
    "Rules: match the style and conventions of the existing code and the project notes. Use only functions, "
    "modules and APIs that exist in the files you're given, the standard library, or the project's declared "
    "dependencies -- never invent them. If something you need is missing or unclear, make the smallest sensible "
    "assumption and say so in your NOTES."
)


def _prompt_for(modality: str, instructions: str, grounding: str = "", preferences: str = "") -> str:
    """What a local model is sent: who it is, the rules, what this project is
    built with and how (from the brief and remembered preferences), then the task."""
    parts = [_PREFACES.get(modality, _PREFACES["general"]), LOCAL_RULES]
    if grounding:
        parts.append("Project notes (from the project's brief):\n" + grounding)
    if preferences:
        parts.append("Remembered preferences and corrections for this project -- follow these:\n" + preferences)
    return "\n\n".join(parts) + "\n\nTask:\n" + instructions


_NOTES = re.compile(r"^\s*NOTES:\s*", re.I | re.M)
MAX_NOTES_CHARS = 500


def _split_notes(reply: str) -> tuple[str, str]:
    """(the reply without its NOTES, the notes). The local model is asked to
    put a few NOTES lines after the file's code block: what it assumed or
    didn't do. They're for the orchestrator, never written into the file."""
    lines = reply.rstrip().splitlines()
    fences = [i for i, line in enumerate(lines) if line.strip().startswith("```")]
    start = fences[-1] + 1 if len(fences) >= 2 else 0
    for i in range(start, len(lines)):
        if _NOTES.match(lines[i]):
            notes = _NOTES.sub("", "\n".join(lines[i:]), count=1).strip()
            if notes.lower().rstrip(".") in ("none", "n/a", ""):
                notes = ""
            return "\n".join(lines[:i]), notes[:MAX_NOTES_CHARS]
    return reply, ""


# Cheap, deterministic tripwires for the clearest local-model failure modes
# (empty output, an outright refusal, or something absurdly short given the
# request). This is not a correctness check -- it can't tell if generated
# code actually works -- it's a floor that catches obviously broken results
# before they reach the frontier model unflagged, so they get escalated to a
# better model or clearly marked instead of silently accepted.
_REFUSAL_MARKERS = (
    "as an ai language model",
    "i cannot ",
    "i can't ",
    "i'm sorry, but",
    "i am unable to",
    "i do not have the ability",
)


# A dedicated judge model's verdict on whether a delegated result actually
# satisfies its instructions -- a real semantic check, on top of (never
# instead of) _looks_suspect()'s free heuristic above. Deliberately excludes
# LOCAL_RULES/grounding/preferences: those are the writer's brief, and the
# judge's only job is "does this fulfill the instructions," not restyling --
# keeping the prompt small keeps the check cheap and fast on an 8B model.
JUDGE_PROMPT = """You are checking another AI model's work before it reaches the model that
assigned the task. You did not write this -- judge it strictly and briefly.

Task it was given:
{instructions}

{file_line}Its output:
{output}

Does this fully do what the task asked, using only things that are actually there (no invented
functions, files or APIs), with nothing the task required left out? Ignore style -- only
completeness and correctness of intent.

Reply with ONLY JSON: {{"pass": true or false, "reason": "one short sentence; if false, name
the specific thing that's missing or wrong"}}"""

# A judge call runs on a thread so it can overlap with verify.check() (see
# _delegate_to_file) instead of adding its own latency on top. This caps how
# long the caller waits for it before giving up and treating it as "no
# verdict" -- an eval hiccup should never stall or fail an otherwise-fine task.
JUDGE_ENV_VAR = "WEDNESDAY_JUDGE"  # "off" skips the judge check entirely
JUDGE_TIMEOUT_SECONDS = 20.0
# Kept small: the judge only needs enough of each to make the call, and a
# huge instructions/output pair would otherwise blow its (small) context.
JUDGE_INSTRUCTIONS_CHARS = 4000
JUDGE_OUTPUT_CHARS = 6000


_UNSET = object()


def _looks_suspect(content: str, instructions: str) -> str | None:
    stripped = content.strip()
    if not stripped:
        return "empty output"
    lowered = stripped.lower()
    for marker in _REFUSAL_MARKERS:
        if marker in lowered:
            return f"looks like a refusal (contains {marker!r})"
    if len(stripped) < 20 and len(instructions) > 80:
        return "suspiciously short for the size of the request"
    return None


class Dispatcher:
    """Resolves a tool call to modality -> catalog entry -> backend, and runs it."""

    def __init__(
        self,
        hardware: HardwareProfile,
        catalog: list[ModelEntry] | None = None,
        installed: set[str] | None = None,
        hooks: ActivityHooks | None = None,
        workspace: Workspace | None = None,
    ):
        self.hardware = hardware
        self.workspace = workspace
        self._desktop = None  # computer.DesktopSession, made on the first desktop_* call
        self.catalog = catalog if catalog is not None else load_catalog()
        # Model tags already on disk, or None if unknown. When known, an
        # installed fitting model wins over a higher-tier one that would have
        # to be downloaded -- otherwise a run silently pulls gigabytes mid-task
        # (a real bug: qwen2.5-coder:14b was fetched during a run while setup
        # had picked the already-installed 7b).
        self.installed = installed
        self.hooks = hooks or ActivityHooks()
        self._resolved_models: dict[str, ModelEntry] = {}
        self._grounding: str | None = None
        self._preferences: str | None = None
        self._judge_entry: ModelEntry | None | object = _UNSET  # resolved once per run, like grounding()
        self._last_delegate_model: str | None = None  # set by _run(); see its docstring
        self._last_delegate_cloud = False  # the most recent writer was a paid cloud model (see _judge_check)
        # The last failing check (run_command matching a test/lint/build
        # pattern) not yet passed on to a delegation, so a re-delegation
        # after a test failure carries the exact error instead of the
        # frontier model having to paste it in by hand.
        self._last_check_failure: str | None = None
        self._check_failure_shown = False
        self.local_tokens_generated = 0  # running total, for usage metrics
        # A per-modality "advanced" override (delegate_target.py) can route
        # to a paid cloud model instead of a free local one -- tracked
        # separately from local_tokens_generated/cost since that's real (or
        # subscription-notional) money, never free local compute. See
        # backends/cloud.py's BackendResult fields for where these come from.
        self.delegate_tokens_generated = 0
        self.delegate_cost_usd = 0.0
        self.delegate_notional_cost_usd = 0.0
        # The same, per paid model (name -> what it did), so usage can show
        # "claude for evaluation, gemini for images" instead of one lump.
        self.delegate_models: dict[str, dict] = {}

    def _tool_name_to_modality(self, tool_name: str) -> str:
        for modality, meta in TASK_MODALITIES.items():
            if meta["tool_name"] == tool_name:
                return modality
        raise ValueError(f"Unknown tool: {tool_name}")

    def _automatic_pick(self, modality: str) -> ModelEntry:
        """The automatic model for a role: best_match(), then the same "they must fit in memory
        together" rule setup uses (catalog.share_text_model), so at run time a docs step doesn't
        evict the coder that the next step needs again."""
        entry = best_match(modality, self.hardware, self.catalog, installed=self.installed)
        if modality not in TEXT_MODALITIES:
            return entry
        picks = {}
        pinned: list[ModelEntry] = []
        for other in TEXT_MODALITIES:
            if other == modality:
                picks[other] = entry
                continue
            target = delegate_target.get(other)
            if target.kind == "ollama":
                pinned_entry = next((e for e in self.catalog if e.name == target.model and e.runtime == "ollama"), None)
                if pinned_entry is not None:
                    pinned.append(pinned_entry)  # it takes memory too
            if target.kind != "auto":
                continue  # a role the user pinned elsewhere isn't ours to share
            try:
                picks[other] = best_match(other, self.hardware, self.catalog, installed=self.installed)
            except NoFittingModelError:
                picks[other] = None
        if picks.get("coding") is None:
            return entry
        return share_text_model(picks, self.hardware, self.installed, planner=self._local_planner(), share_installed=True, also_loaded=tuple(pinned), catalog=self.catalog).get(modality) or entry

    def _local_planner(self) -> ModelEntry | None:
        """The local orchestrator's catalog entry, when the planner is a local model this machine has."""
        from wednesday import config

        model = os.environ.get(config.FRONTIER_MODEL_ENV_VAR, "")
        if not model.startswith(("ollama/", "ollama_chat/")):
            return None
        name = model.split("/", 1)[1]
        if self.installed is not None and name not in self.installed:
            return None
        return next((e for e in self.catalog if e.name == name and e.runtime == "ollama"), None)

    def resolve(self, modality: str) -> ModelEntry:
        if modality not in self._resolved_models:
            target = delegate_target.get(modality)
            if target.kind == "ollama":
                # An explicit pin: use it as-is, download-approval flow and
                # all (see _run()) -- never silently substituted, unlike the
                # automatic stand-in logic below, which only exists to avoid
                # surprising an automatic pick with an unwanted download.
                entry = next(
                    (m for m in self.catalog if m.modality == modality and m.name == target.model), None,
                )
                if entry is None and self.installed and target.model in self.installed:
                    # A model typed in by hand: no catalog entry, but it's on disk.
                    from wednesday import model_fit

                    entry = model_fit.entry_for(target.model, model_fit.installed_sizes(), modality)
                if entry is None:
                    # A stale pin (catalog changed since, or hand-edited
                    # config) degrades to automatic rather than crashing the
                    # task -- delegate_target.parse() already applies this
                    # same policy to a garbled saved value.
                    entry = best_match(modality, self.hardware, self.catalog, installed=self.installed)
            elif target.is_cloud:
                # A synthetic, non-catalog entry: no hardware-fit fields
                # apply to a cloud model, and it's never a download (see
                # _run()'s runtime == "ollama" gate). backends/cloud.py
                # reads .provider to pick the right API key/CLI login.
                entry = ModelEntry(
                    name=target.model, modality=modality, runtime=target.kind, provider=target.provider,
                    min_vram_gb=0, min_ram_gb=0, disk_gb=0, quality_tier=0,
                )
            else:
                entry = self._automatic_pick(modality)
                if self.installed is not None and entry.name not in self.installed and modality in TEXT_MODALITIES:
                    # Nothing installed for this modality: an installed model of
                    # another text modality can do the job (a coder writes a fine
                    # README) rather than pulling gigabytes mid-task. Seen live: a
                    # "general" subtask silently downloaded qwen2.5:3b.
                    stand_ins = [
                        m
                        for other in TEXT_MODALITIES
                        if other != modality
                        for m in candidates(other, self.hardware, self.catalog, self.installed)
                        if m.name in self.installed and m.runtime == entry.runtime
                    ]
                    if stand_ins:
                        entry = max(stand_ins, key=lambda m: m.quality_tier)
            self._resolved_models[modality] = entry
        return self._resolved_models[modality]

    def context_limit(self, entry: ModelEntry) -> int | None:
        """The context window `entry` can run with on this machine (None:
        the default cap). Every prompt it's given is sized to fit this: the
        memory limit, the length the model was trained for (Ollama silently
        caps the window there and cuts the prompt), and a smaller window
        after it recently ran out of memory."""
        backend = BACKENDS.get(entry.runtime)
        trained = backend.trained_context(entry.name) if hasattr(backend, "trained_context") else None
        limits = [x for x in (context_limit(entry, self.hardware), trained, _shrunk_window(entry.name)) if x]
        return min(limits) if limits else None

    def grounding(self) -> str:
        """The brief's stack/commands/conventions, for every delegated task
        (read once per task: /goals may have changed it since the last one)."""
        if self._grounding is None:
            self._grounding = brief.grounding_for_local(self.workspace.root) if self.workspace is not None else ""
        return self._grounding

    def preferences(self) -> str:
        """Remembered facts, in the form the local models get (feedback/user/
        project types only -- not raw pointers/references)."""
        if self._preferences is None:
            from wednesday import memory

            self._preferences = memory.facts_for_local(self.workspace.root) if self.workspace is not None else ""
        return self._preferences

    @staticmethod
    def _decision_pin() -> str | None:
        """The Decision model the user chose (an Ollama tag), or None for automatic."""
        value = os.environ.get(config.DECISION_MODEL_ENV_VAR, "").strip()
        return None if value.lower() in ("", "auto") else value

    def judge(self, exclude: str | None = None) -> ModelEntry | None:
        """The dedicated judge model (modality="judge" in the catalog,
        e.g. atla/selene-mini -- specifically benchmarked as a judge, so
        preferred), resolved once per run and cached, like grounding().
        Never triggers its own download either way -- an eval feature is
        not worth a surprise multi-GB pull.

        When it isn't installed, falls back to a *different* already-installed
        text model (coding/docs/general) -- same reasoning as resolve()'s
        TEXT_MODALITIES stand-in: reusing what's on disk beats a fresh
        download. `exclude` is the model that produced the output being
        judged; deliberately never picked as its own judge -- self-grading
        is exactly the bias a dedicated judge model exists to avoid, and on
        the common single-local-model machine (see catalog.py's balanced
        picks: often just one model fits at all) there's nothing else to
        fall back to, so the check is skipped rather than run at a known
        disadvantage on every single task. None whenever there's no other
        installed model to judge with."""
        pinned = self._decision_pin()
        if pinned and pinned != exclude and (self.installed is None or pinned in self.installed):
            return next((e for e in self.catalog if e.name == pinned), None) or ModelEntry(
                name=pinned, modality="judge", runtime="ollama", min_vram_gb=0, min_ram_gb=0, disk_gb=1.0, quality_tier=0,
            )
        if self._judge_entry is _UNSET:
            fitting = candidates("judge", self.hardware, self.catalog, self.installed)
            if self.installed is not None:
                fitting = [c for c in fitting if c.name in self.installed]
            self._judge_entry = max(fitting, key=lambda m: m.quality_tier) if fitting else None
        if self._judge_entry is not None:
            return self._judge_entry
        if self.installed is None:
            return None  # unknown what's on disk: never guess at a stand-in
        stand_ins = [
            m
            for modality in TEXT_MODALITIES
            for m in candidates(modality, self.hardware, self.catalog, self.installed)
            if m.name in self.installed and m.name != exclude
        ]
        # A stand-in judge is only worth it if it's already loaded: loading a
        # second big model just to second-guess the first (and evicting the
        # writer or the planner to make room) made every step much slower.
        # A dedicated or pinned Decision model is still always used.
        resident = resident_models()
        if resident is not None:
            stand_ins = [m for m in stand_ins if m.name in resident]
        return max(stand_ins, key=lambda m: m.quality_tier) if stand_ins else None

    def _judge_check(self, instructions: str, output: str, rel: str | None = None, exclude: str | None = None) -> str | None:
        """A judge model's verdict on whether `output` actually satisfies
        `instructions` -- a real semantic check, layered on top of (never
        instead of) _looks_suspect()'s free heuristic, which still runs
        unconditionally elsewhere. None when nothing installed can judge,
        the call times out, or its reply doesn't parse as the expected
        JSON -- never raises, since an eval hiccup must never fail a task
        that was otherwise fine. A short, specific reason string when it
        flagged something."""
        # Two cases where a judge only adds noise (reported: a local gemma3:12b stand-in kept
        # "rejecting" a paid Haiku's HTML for fine details like column order, and the task summary
        # showed red Problems each time): the writer is a stronger paid model than any local
        # judge, or the user switched the check off (WEDNESDAY_JUDGE=off).
        # (A Decision model the user picked on purpose is used even for a paid writer: that is the cheap
        # check such a model is for.)
        if os.environ.get(JUDGE_ENV_VAR, "").strip().lower() in ("off", "0", "false", "no"):
            return None
        if self._last_delegate_cloud and not self._decision_pin():
            return None
        entry = self.judge(exclude)
        if entry is None:
            return None
        prompt = JUDGE_PROMPT.format(
            instructions=instructions[:JUDGE_INSTRUCTIONS_CHARS],
            file_line=f"File `{rel}`:\n" if rel else "",
            output=output[:JUDGE_OUTPUT_CHARS],
        )
        try:
            result = BACKENDS[entry.runtime].generate(entry.name, prompt, context_limit=self.context_limit(entry))
        except Exception:  # noqa: BLE001 - see docstring
            return None
        self.local_tokens_generated += result.get("tokens", 0)
        verdict = _extract_json(result.get("content", ""))
        if not isinstance(verdict, dict) or verdict.get("pass") is not False:
            return None
        return str(verdict.get("reason") or "the judge model flagged this output").strip() or "the judge model flagged this output"

    def _judge_check_async(
        self, instructions: str, output: str, rel: str | None = None, exclude: str | None = None
    ) -> Callable[[], str | None]:
        """Starts the judge check on a thread and returns a function that
        joins it. Lets a caller (see _delegate_to_file) do other local work
        -- the syntax check -- while the judge call is in flight, instead of
        paying its latency on top."""
        holder: dict[str, str | None] = {}

        def run() -> None:
            holder["reason"] = self._judge_check(instructions, output, rel, exclude)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()

        def join() -> str | None:
            thread.join(timeout=JUDGE_TIMEOUT_SECONDS)
            return holder.get("reason")  # None if it's still not done or found nothing

        return join

    def prompt_chars(self, modality: str, output_tokens: int = MAX_OUTPUT_TOKENS) -> int:
        """How much task text the model for `modality` can take beside its
        reply, after the fixed preamble (rules and project notes)."""
        preamble = len(_prompt_for(modality, "", self.grounding(), self.preferences()))
        try:
            entry = self.resolve(modality)
        except Exception:  # noqa: BLE001 - no model: the call will fail with its own error
            return prompt_budget(None, output_tokens) - preamble
        return prompt_budget(self.context_limit(entry), output_tokens) - preamble

    def _retry_candidate(self, modality: str, current: ModelEntry) -> ModelEntry | None:
        """A different model for `modality` to retry with, if this
        hardware fits more than one. `resolve()` already picks the single
        best-fitting model up front, so on most machines there is no
        "better" model to escalate to -- this only helps when several
        models tie or otherwise fit; the fallback for everyone else is
        `_reinforced_instructions()` retrying the *same* model. Prefers the
        highest quality_tier among the alternatives, on a one-off basis
        that never changes `resolve()`'s cached pick for the rest of the run.
        """
        # A model the user chose for this role (a paid one, or a local one they pinned) is never swapped
        # for another: reported with a screenshot, where Coding was claude-sonnet-5 and an installed
        # qwen3-coder:30b wrote files after Sonnet's attempts failed. The retry uses the chosen model again.
        if current.runtime in ("api", "cli") or delegate_target.get(modality).kind != "auto":
            return None
        alternatives = [c for c in candidates(modality, self.hardware, self.catalog, self.installed) if c.name != current.name]
        if self.installed is not None:
            # A retry is not worth a surprise multi-GB download; with nothing
            # else installed, the caller retries the same model instead.
            alternatives = [c for c in alternatives if c.name in self.installed]
        # The prompt was sized for the current model's window; a model with a
        # smaller one would have it cut off.
        window = self.context_limit(current) or 0
        alternatives = [c for c in alternatives if (self.context_limit(c) or 0) >= window]
        return max(alternatives, key=lambda m: m.quality_tier) if alternatives else None

    def _reinforced_instructions(self, instructions: str, reason: str) -> str:
        return (
            f"{instructions}\n\n(Your previous attempt at this was rejected: {reason}. "
            "Provide a complete, direct response this time -- do not refuse and do not "
            "leave it incomplete.)"
        )

    def _run(self, modality: str, entry: ModelEntry, instructions: str, on_delegate: DelegateCallback | None) -> dict:
        hooks = self.hooks
        on_delegate = on_delegate or hooks.on_delegate
        if on_delegate is not None:
            on_delegate(modality, entry)
        # Tracks whichever model actually produced the most recent attempt,
        # so a judge check right after _delegate()/_delegate_to_file() can
        # exclude the real writer -- not resolve()'s cached first-choice
        # pick, which can differ after a crash-retry switches to another
        # installed model (see _recover()).
        self._last_delegate_model = entry.name
        self._last_delegate_cloud = entry.runtime in ("api", "cli")
        backend = BACKENDS[entry.runtime]
        on_pull = (lambda event: hooks.on_pull(entry.name, event)) if hooks.on_pull else None
        if self.installed is not None and entry.name not in self.installed and entry.runtime == "ollama":
            # A download is a big, visible change: ask like any other.
            approver = self.workspace.approver if self.workspace is not None else None
            size = f"about {entry.disk_gb:g} GB" if entry.disk_gb else "a large download"
            if approver is None or not approver("download", f"Download {entry.name}", f"{entry.name} ({size}) for {modality} work"):
                raise DownloadDeclined(
                    f"{entry.name} isn't downloaded and the download wasn't approved; no {modality} model is available. "
                    "Tell the user, or use a different tool."
                )
            backend.ensure_available(entry.name, on_progress=on_pull)
            self.installed.add(entry.name)
            from wednesday import upgrades

            upgrades.mark_managed(entry.name)  # wednesday downloaded it, so an upgrade may replace it
        # entry.provider is only set for a cloud delegate target (see
        # resolve()); Ollama's backend doesn't accept the kwarg at all, so
        # it's only added when there's actually a provider to pass.
        extra = {"provider": entry.provider} if entry.provider else {}
        backend.ensure_available(entry.name, on_progress=on_pull, **extra)
        started = time.monotonic()
        window = {"context_limit": self.context_limit(entry), **extra}
        prompt = _prompt_for(modality, instructions, self.grounding(), self.preferences())
        if hooks.on_token is not None:
            result = backend.generate(entry.name, prompt, on_token=hooks.on_token, **window)
        else:
            result = backend.generate(entry.name, prompt, **window)
        tokens = result.get("tokens", 0)
        if entry.runtime in ("api", "cli"):
            # A cloud delegate target: real (or subscription-notional)
            # money, never free local compute -- kept apart in usage
            # accounting (see cli.py's /usage panel). Checked explicitly
            # (not "not ollama") so a non-Ollama *local* backend (a test
            # stub, or a future runtime) still counts as free local compute.
            self.delegate_tokens_generated += tokens
            self.delegate_cost_usd += result.get("cost_usd", 0.0)
            self.delegate_notional_cost_usd += result.get("notional_cost_usd", 0.0)
            self._note_paid_model(entry, modality, tokens, result.get("cost_usd", 0.0), result.get("notional_cost_usd", 0.0))
        else:
            self.local_tokens_generated += tokens  # every attempt costs local compute, retries included
        if hooks.on_done is not None:
            hooks.on_done(modality, entry, tokens, time.monotonic() - started)
        return result

    def dispatch(self, tool_name: str, args: dict | str, on_delegate: DelegateCallback | None = None) -> str:
        """Run one tool call. `args` is the call's arguments object; a bare
        string is accepted as {"instructions": ...} for older callers.
        """
        if isinstance(args, str):
            args = {"instructions": args}
        if tool_name in DIRECT_TOOLS:
            return self._direct(tool_name, args)
        if tool_name.startswith("desktop_"):
            return self._desktop_call(tool_name, args)
        if tool_name == IMAGE_TOOL:
            return self._generate_image(args, on_delegate)
        modality = self._tool_name_to_modality(tool_name)
        try:
            return self._dispatch_delegate(modality, args, on_delegate)
        except LocalModelOutOfMemory as exc:
            # Not enough memory for this window right now. Halve it, remember
            # that for a while, and run the whole step again: the prompt is
            # re-sized (reference files trimmed, and the orchestrator told).
            entry = self.resolve(modality)
            window = self.context_limit(entry) or max_context()
            smaller = window // 2
            short = (
                "so memory is short on this machine right now (other apps, or another model still loaded). "
                "Nothing was written. Tell the user: closing other apps, or /upgrade to a model that fits, would help."
            )
            if smaller < MIN_NUM_CTX:
                raise LocalModelOutOfMemory(f"{exc}. It doesn't fit even with the smallest context window, {short}") from None
            _shrunk_windows[entry.name] = (smaller, time.monotonic())
            if self.hooks.on_tool is not None:
                self.hooks.on_tool("retry", f"{entry.name} didn't fit in memory with a {window:,}-token window; retrying with {smaller:,}")
            try:
                result = self._dispatch_delegate(modality, args, on_delegate)
            except LocalModelOutOfMemory as again:
                raise LocalModelOutOfMemory(f"{again}. It still didn't fit with half the context window ({smaller:,} tokens), {short}") from None
            return _with_notes(result, [f"{entry.name} ran with a {smaller:,}-token context window because memory was short ({exc})"])

    def _note_paid_model(self, entry: ModelEntry, modality: str, tokens: int, cost: float, notional: float) -> None:
        """Count one call to a paid (cloud) model under its own name."""
        slot = self.delegate_models.setdefault(
            entry.name,
            {"provider": entry.provider or "", "kind": entry.runtime, "roles": [], "runs": 0, "tokens": 0,
             "cost_usd": 0.0, "notional_cost_usd": 0.0},
        )
        if modality not in slot["roles"]:
            slot["roles"].append(modality)
        slot["runs"] += 1
        slot["tokens"] += tokens
        slot["cost_usd"] += cost
        slot["notional_cost_usd"] += notional

    def _generate_image(self, args: dict, on_delegate: DelegateCallback | None) -> str:
        """Generate one image with the chosen cloud image model and save it
        (after approval) where the orchestrator said. Failures that the
        orchestrator can act on come back as text; a failed provider call
        raises, like any delegation, and is counted as a failed step."""
        target = delegate_target.get("image")
        if not target.is_cloud:
            return (
                f"{IMAGE_TOOL} failed: no image model is chosen, so nothing was generated. Tell the user they can pick "
                "one (a paid cloud model) with `wednesday advanced-model image <value>`, or in Advanced mode of the "
                "app's Models section."
            )
        instructions = str(args.get("instructions") or "").strip()
        path = str(args.get("path") or "").strip()
        if not instructions or not path:
            return f"{IMAGE_TOOL} failed: it needs `instructions` (describe the image) and `path` (where to save it, e.g. assets/hero.png)."
        if self.workspace is None:
            return f"{IMAGE_TOOL} needs a project folder, and none is open."
        try:
            self.workspace.resolve(path)
        except WorkspaceError as exc:
            return f"Cannot write {path}: {exc}"

        entry = ModelEntry(
            name=target.model, modality="image", runtime=target.kind, provider=target.provider,
            min_vram_gb=0, min_ram_gb=0, disk_gb=0, quality_tier=0,
        )
        backend = _image_backend if target.kind == "api" else _image_cli_backend
        self._last_delegate_model = entry.name
        # Money: an image through an API key is billed per image, and a
        # subscription doesn't cover that. Refuse past the user's monthly limit
        # (nothing billed), and ask first, saying what it costs.
        estimate = provider_check.image_price(target.model) if target.kind == "api" else None
        if target.kind == "api":
            if over := spend.check(target.provider, estimate):
                return (
                    f"{IMAGE_TOOL} failed: {over}. Nothing was generated or billed. Tell the user; they can raise "
                    "the limit with `wednesday budget`, or continue without the image."
                )
            used, cap = spend.spent(target.provider), spend.budget(target.provider)
            price = f"about ${estimate:.3f}" if estimate else "billed at the provider's price (not known in advance for this model)"
            detail = (
                f"{target.model}: {price}, charged to your {target.provider} API key (a subscription doesn't cover API use). "
                f"This month so far: ${used:.2f}" + (f" of your ${cap:.2f} limit." if cap else " (no limit set).")
            )
            if not self.workspace.approver("spend", f"Generate an image with {target.model}", detail):
                return f"The user declined generating an image with {target.model}; nothing was generated or billed."
        announce = on_delegate or self.hooks.on_delegate
        if announce is not None:
            announce("image", entry)
        started = time.monotonic()
        try:
            image = backend.generate(target.model, instructions, provider=target.provider)
        except CloudProviderNotConfigured as exc:
            return f"{IMAGE_TOOL} failed: {exc}"
        except Exception as exc:  # noqa: BLE001 - reported to the orchestrator as a failed step
            raise RuntimeError(f"the {target.model} image request failed: {exc}") from exc
        # What was really spent: LiteLLM's figure if it has one, else the known
        # price -- so a model it can't price still counts against the limit.
        billed = max(image.cost_usd, estimate or 0.0) if target.kind == "api" else image.cost_usd
        if target.kind == "api":
            spend.record(target.provider, billed, target.model)
        self.delegate_cost_usd += billed  # real, billed money: kept with the other paid delegates
        self._note_paid_model(entry, "image", 0, billed, 0.0)
        if self.hooks.on_done is not None:
            self.hooks.on_done("image", entry, 0, time.monotonic() - started)

        suffixes = _IMAGE_SUFFIXES[image.mime_type]
        note = ""
        if not path.lower().endswith(suffixes):
            path = str(Path(path).with_suffix(suffixes[0]))
            note = f" (saved as {path}: the image is {image.mime_type.split('/')[1].upper()})"
        result = self.workspace.write_bytes(path, image.data, image.mime_type)
        if self.hooks.on_tool_result is not None:
            self.hooks.on_tool_result("write", result.splitlines()[0])
        if not result.startswith(("Created ", "Updated ")):
            return result + f"\nThe image was generated (and billed) by {entry.name} but not saved."
        cost = (
            f" Cost: ${billed:.3f}." if billed
            else " Included in the user's plan (it counts toward its image allowance)." if target.kind == "cli" else ""
        )
        return f"{result.rstrip()}{note}\nGenerated by {entry.name}.{cost} The image itself isn't shown to you; describe it from your instructions."

    def _dispatch_delegate(self, modality: str, args: dict, on_delegate: DelegateCallback | None) -> str:
        instructions = str(args.get("instructions") or "")
        if args.get("path") and self._last_check_failure and not self._check_failure_shown:
            # A check failed since the last write and hasn't been carried
            # forward yet: hand the exact failure to the model writing the
            # fix, rather than relying on the orchestrator to paste it in.
            self._check_failure_shown = True
            instructions = (
                f"{instructions}\n\n(The project's checks failed after the last change -- fix this too:\n"
                f"{self._last_check_failure}\n)"
            )
        if (code := _code_lines(instructions)) > MAX_CODE_LINES_IN_INSTRUCTIONS:
            return (
                f"{TASK_MODALITIES[modality]['tool_name']} failed: your instructions contain {code} lines of code, and "
                "writing code is the local model's job (you're the paid model). Nothing was sent. Describe what's "
                "needed instead: the behaviour, names, signatures and constraints; name existing files in context_files."
            )
        path = args.get("path")
        if path:
            return self._delegate_to_file(modality, instructions, args.get("context_files"), str(path), on_delegate)
        room = self.prompt_chars(modality) - len(instructions) - PROMPT_OVERHEAD
        context, notes = self._context_block(args.get("context_files"), room)
        content, warning = self._delegate(modality, instructions + context, on_delegate)
        if not warning:
            # Nothing else runs concurrently on this path (no file write, no
            # syntax check to hide behind), so the judge call just adds its
            # own short wait here instead of overlapping with something else.
            # _last_delegate_model is whichever model actually produced
            # `content` (not necessarily resolve()'s first-choice pick, if a
            # crash-retry switched models) -- named here only to keep the
            # judge (when it's a stand-in, not the dedicated model) from
            # grading its own output.
            if judge_reason := self._judge_check(instructions, content, exclude=self._last_delegate_model):
                warning = f"[WARNING: the judge model flagged this result ({judge_reason}) -- verify before use, or delegate again with clearer/simpler instructions]"
        return _with_notes(f"{warning}\n\n{content}" if warning else content, notes)

    def _context_block(self, paths, room: int) -> tuple[str, list[str]]:
        """Files named in context_files, attached for the local model, and
        notes for the orchestrator about any that were cut or left out. They
        go from disk straight to the local model: the orchestrator never
        reads them, which is the point (reading them itself costs frontier
        tokens twice -- once to read, again to paste them into instructions).

        `room` is what's left of the local model's context window. Anything
        past it would be dropped by Ollama without a word -- and the model
        would lose its instructions, not the files -- so files are cut here,
        visibly, and the orchestrator is told which."""
        if not paths or self.workspace is None:
            return "", []
        if isinstance(paths, str):
            paths = [paths]
        room = max(0, min(room, MAX_CONTEXT_CHARS))
        blocks, notes, used = [], [], 0
        for raw in list(paths)[:MAX_CONTEXT_FILES]:
            try:
                target = self.workspace.resolve(str(raw))
                text = keyguard.redact(target.read_text(errors="replace"))
            except (WorkspaceError, OSError) as exc:
                blocks.append(f"\n[context file {raw} unavailable: {exc}]")
                notes.append(f"context file {raw} was unavailable ({exc})")
                continue
            left = room - used
            if left <= 0:
                blocks.append(f"\n[context file {raw} left out: context limit reached]")
                notes.append(f"context file {raw} was left out: the local model's context was full")
                continue
            if len(text) > left:
                notes.append(f"context file {raw} was cut to its first {left:,} of {len(text):,} characters to fit")
                text = text[:left] + "\n[... cut to fit ...]"
            used += len(text)
            blocks.append(f"\n\nFile `{self.workspace.rel(target)}`:\n```\n{text}\n```")
        if len(paths) > MAX_CONTEXT_FILES:
            notes.append(f"only the first {MAX_CONTEXT_FILES} context files were attached")
        return ("\n\nReference files:" + "".join(blocks) if blocks else ""), notes

    def _delegate(self, modality: str, instructions: str, on_delegate: DelegateCallback | None) -> tuple[str, str | None]:
        """(content, warning or None), with one automatic retry when the first
        attempt errors (a crash, timeout, out of memory) or looks suspect."""
        entry = self.resolve(modality)
        try:
            result = self._run(modality, entry, instructions, on_delegate)
        except (DownloadDeclined, LocalModelOutOfMemory, LocalPromptTooLarge):
            # The user's decision, or a size problem: the same prompt would
            # fail the same way. Memory is handled in dispatch() with a
            # smaller window; a too-large prompt goes to the orchestrator.
            raise
        except Exception as first_error:  # noqa: BLE001 - recover here before bothering the orchestrator
            return self._recover(modality, entry, instructions, on_delegate, first_error)
        if result["type"] == "file":
            return f"[generated file: {result['content']}]", None
        if result.get("truncated"):
            return result["content"], _cut_off_warning(modality)  # retrying the same thing would cut off again

        reason = _looks_suspect(result["content"], instructions)
        if reason is None:
            return result["content"], None

        retry_entry = self._retry_candidate(modality, entry) or entry
        retry_instructions = instructions if retry_entry is not entry else self._reinforced_instructions(instructions, reason)
        retry_result = self._run(modality, retry_entry, retry_instructions, on_delegate)
        if retry_result["type"] == "file":
            return f"[generated file: {retry_result['content']}]", None
        if retry_result.get("truncated"):
            return retry_result["content"], _cut_off_warning(modality)
        retry_reason = _looks_suspect(retry_result["content"], instructions)
        if retry_reason is None:
            return retry_result["content"], None
        return retry_result["content"], (
            f"[WARNING: this {modality} result may be unreliable ({retry_reason}) -- verify before use, "
            "or delegate again with clearer/simpler instructions]"
        )

    def _recover(
        self, modality: str, entry: ModelEntry, instructions: str, on_delegate: DelegateCallback | None, error: Exception
    ) -> tuple[str, str | None]:
        """The first attempt raised. Try once more -- another installed model
        if there is one, else the same model told what went wrong -- and
        only if that fails too, raise an error naming everything tried."""
        retry_entry = self._retry_candidate(modality, entry) or entry
        retry_instructions = (
            instructions
            if retry_entry is not entry
            else f"{instructions}\n\n(A previous attempt at this failed with: {error}. Try again, keeping the answer focused.)"
        )
        try:
            result = self._run(modality, retry_entry, retry_instructions, on_delegate)
        except Exception as second_error:  # noqa: BLE001 - reported with both causes
            tried = entry.name if retry_entry is entry else f"{entry.name}, then {retry_entry.name}"
            raise RuntimeError(
                f"the local {modality} model failed twice (tried {tried}). First: {error}. Then: {second_error}"
            ) from second_error
        if result["type"] == "file":
            return f"[generated file: {result['content']}]", None
        if result.get("truncated"):
            return result["content"], _cut_off_warning(modality)
        reason = _looks_suspect(result["content"], instructions)
        if reason is None:
            return result["content"], None
        return result["content"], (
            f"[WARNING: this {modality} result may be unreliable ({reason}; an earlier attempt failed: {error}) "
            "-- verify before use, or delegate again with clearer/simpler instructions]"
        )

    def _delegate_to_file(
        self, modality: str, instructions: str, context_files, path: str, on_delegate: DelegateCallback | None
    ) -> str:
        if self.workspace is None:
            return "No project folder is open, so nothing can be written; omit `path` to get the text back."
        try:
            target = self.workspace.resolve(path)
        except WorkspaceError as exc:
            return f"Cannot write {path}: {exc}"
        rel = self.workspace.rel(target)
        current = target.read_text(errors="replace") if target.is_file() else None
        directive = (
            f"\n\nWrite the COMPLETE contents of the file `{rel}`. Reply with the file's contents in one code block, "
            "then, after the block, at most three short lines starting with NOTES: -- anything you assumed or "
            "couldn't do (or NOTES: none). Nothing before the code block."
        )
        current_block = ""
        if current is not None:
            current_block = (
                f"\n\nCurrent contents of `{rel}` (change what the task needs, keep the rest):\n```\n{current}\n```"
                f"\n\nNow write the complete new contents of `{rel}`."  # restated: a long file buries the task
            )
        room = self.prompt_chars(modality) - len(instructions) - len(directive) - len(current_block) - PROMPT_OVERHEAD
        tool = TASK_MODALITIES[modality]["tool_name"]
        if current is not None and room < 0:
            # The file alone doesn't fit next to room for the rewrite. Cutting
            # it and asking for "the complete file" would lose the rest of it.
            return (
                f"{tool} failed: {rel} is too large ({len(current.splitlines())} lines) for a local model to rewrite "
                "whole within its context window. Nothing was sent or written. Split the change: delegate without "
                "`path` for just the part that changes and apply it with edit_file, or move part of the file into "
                "a new, smaller module first."
            )
        context, notes = self._context_block(context_files, room)
        task = instructions + context + directive + current_block
        content, warning = self._delegate(modality, task, on_delegate)
        if warning:
            return _with_notes(f"{warning}\n\nNothing was written to {rel}. The local model returned:\n{content[:2000]}", notes)
        body, model_notes = _split_notes(content)
        written = _extract_file_content(body)
        if written is None:
            return _with_notes(
                f"{_cut_off_warning(modality)}\n\nNothing was written to {rel}: the reply opened a code block and never closed it.",
                notes,
            )

        # Started now, joined just before the report is assembled: overlaps
        # with the syntax check (and its retry, below) instead of adding its
        # own wait on top of them. _last_delegate_model (set by _run(), not
        # resolve()'s cached first-choice pick) is whichever model actually
        # produced `written`, in case an earlier crash-retry switched models.
        join_judge = self._judge_check_async(instructions, written, rel, exclude=self._last_delegate_model)

        # Check it parses before the user is asked about it. One free local
        # retry with the exact error; the paid orchestrator only hears about
        # it if the local model can't fix it.
        language, error = verify.check(rel, written)
        if error:
            self._log_correction("syntax", rel, error)
            if self.hooks.on_tool is not None:
                self.hooks.on_tool("retry", f"{rel}: {error[:120]}; asking the local model to fix it")
            retry = f"{task}\n\nYour previous version of `{rel}` failed a syntax check: {error}\nFix it and write the complete file again."
            content, warning = self._delegate(modality, retry, on_delegate)
            if not warning:
                body, model_notes = _split_notes(content)
                fixed = _extract_file_content(body)
                if fixed is not None:
                    written = fixed
                    # The fix changed what's actually being written, so the
                    # first judge call (on the pre-fix content) is stale --
                    # start a fresh one on the fixed content, overlapping
                    # with this second syntax check the same way. The retry
                    # may have run on a different model too, so re-read
                    # _last_delegate_model rather than reuse the old exclude.
                    join_judge = self._judge_check_async(instructions, written, rel, exclude=self._last_delegate_model)
                    language, error = verify.check(rel, written)
            if error or warning:
                self._log_correction("syntax (still failing)", rel, error or warning)
                return _with_notes(
                    f"{tool} failed: the local model's {rel} doesn't parse, even after one retry with the error "
                    f"({error or warning}). Nothing was written. Try smaller or clearer instructions, or split the file.",
                    notes,
                )
        checked = f"Syntax check: {language} parses." if language else ""
        judge_reason = join_judge()  # by now it's had the whole syntax check (and any retry) to finish

        result = self.workspace.write_file(rel, written)
        if self.hooks.on_tool_result is not None:
            self.hooks.on_tool_result("write", result.splitlines()[0])
        if not result.startswith(("Created ", "Updated ")):
            return _with_notes(result, notes)
        # The user saw the full diff when approving -- the write already
        # happened either way, same as _looks_suspect()'s WARNING elsewhere
        # never blocks a write, only flags it for the orchestrator to notice
        # and re-delegate.
        lines = written.splitlines()
        preview = "\n".join(lines[:RESULT_PREVIEW_LINES])
        more = f"\n[... {len(lines) - RESULT_PREVIEW_LINES} more lines; read_file {rel} if you need to check them]" if len(lines) > RESULT_PREVIEW_LINES else ""
        report = [result.splitlines()[0]]
        if judge_reason:
            report.insert(0, f"[WARNING: the judge model flagged this file ({judge_reason}) -- verify before use, or delegate again with clearer/simpler instructions]")
        if checked:
            report.append(checked)
        if model_notes:
            report.append(f"The local model's notes: {model_notes}")
        return _with_notes("\n".join(report) + f"\nFirst lines:\n{preview}{more}", notes)

    def _log_correction(self, kind: str, path: str, detail: str) -> None:
        if self.workspace is not None:
            from wednesday import memory

            memory.note_correction(self.workspace.root, kind, path, detail)

    def _desktop_call(self, tool_name: str, args: dict) -> str:
        """A desktop_* tool (computer/): one session per task, reviewed through the workspace's approver."""
        from wednesday import computer

        if self._desktop is None:
            approver = self.workspace.approver if self.workspace is not None else None
            scratch = self.workspace.scratch if self.workspace is not None else None
            self._desktop = computer.DesktopSession(approver, scratch)
        if self.hooks.on_tool is not None:
            self.hooks.on_tool(tool_name, _summarize(tool_name, args))
        result = keyguard.redact(self._desktop.run(tool_name, args))  # a window title can show a key
        if self.hooks.on_tool_result is not None:
            self.hooks.on_tool_result(tool_name, result)
        return result

    def _direct(self, tool_name: str, args: dict) -> str:
        """A tool the orchestrator runs itself. Failures come back as text so
        the orchestrator can adjust, never as an exception.
        """
        hooks = self.hooks
        if tool_name == "update_todos":
            todos = [t for t in (args.get("todos") or []) if isinstance(t, dict) and t.get("content")]
            if hooks.on_todos is not None:
                hooks.on_todos(todos)
            return f"Plan updated ({sum(t.get('status') == 'completed' for t in todos)}/{len(todos)} done)."

        if hooks.on_tool is not None:
            hooks.on_tool(tool_name, _summarize(tool_name, args))
        try:
            if tool_name in ("remember", "forget"):
                result = self._memory_call(tool_name, args)
            elif tool_name in WEB_TOOLS:
                target = args.get("query") or args.get("url") or args.get("instructions") or ""
                runner = web.web_search if tool_name == "web_search" else web.fetch_url
                result = runner(str(target))
            else:
                if self.workspace is None:
                    return f"{tool_name} needs a project folder, and none is open."
                result = keyguard.redact(self._workspace_call(tool_name, args))  # no key ever reaches a model
        except (web.WebError, WorkspaceError) as exc:
            result = f"{tool_name} failed: {exc}"
        except KeyError as exc:
            result = f"{tool_name} is missing the required argument {exc}; check the tool's parameters."
        except (TypeError, ValueError) as exc:
            result = f"{tool_name} got bad arguments ({exc}); check the tool's parameters."
        if hooks.on_tool_result is not None:
            hooks.on_tool_result(tool_name, result)
        return result

    def _memory_call(self, tool_name: str, args: dict) -> str:
        from wednesday import memory

        if self.workspace is None:
            return f"{tool_name} needs a project folder, and none is open."
        root = self.workspace.root
        if tool_name == "remember":
            name = memory.remember(root, args["name"], args["content"], args.get("description", ""), args.get("type", "project"))
            return f"Remembered {name}."
        return f"Forgot {args['name']}." if memory.forget_fact(root, args["name"]) else f"No memory named {args['name']!r}."

    def _workspace_call(self, tool_name: str, args: dict) -> str:
        ws = self.workspace
        if tool_name == "read_file":
            return ws.read_file(args["path"], args.get("offset") or 1, args.get("limit") or 400)
        if tool_name == "list_files":
            return ws.list_files(args.get("path") or ".", args.get("pattern") or "")
        if tool_name == "search":
            return ws.search(args["pattern"], args.get("path") or ".", args.get("glob") or "")
        if tool_name == "edit_file":
            if _CODE_FILE.search(str(args.get("path") or "")) and not planner_may_edit_code():
                return (
                    f"edit_file failed: {args.get('path')} is code, and code is written only by the coding model. Nothing "
                    f"was changed. Call delegate_coding_task with path={args.get('path')!r} and describe the change "
                    "(what to change and why, the exact error if fixing one); the current file is sent along automatically."
                )
            new_lines = len(str(args["new_string"]).splitlines())
            if new_lines > MAX_EDIT_LINES:
                return (
                    f"edit_file failed: that edit writes {new_lines} lines, and edit_file is for small fix-ups (up to "
                    f"{MAX_EDIT_LINES}). Nothing was changed. Have a local model write it: delegate_coding_task with "
                    f"path={args['path']!r}, describing the change."
                )
            return ws.edit_file(args["path"], args["old_string"], args["new_string"])
        if tool_name == "make_dir":
            return ws.make_dir(args["path"])
        if tool_name == "move_path":
            return ws.move_path(args["source"], args["destination"])
        if tool_name == "delete_path":
            return ws.delete_path(args["path"], bool(args.get("recursive")))
        if tool_name == "run_command":
            command = args.get("command") or args.get("instructions") or ""
            if _code_written_by(command) and not planner_may_edit_code():
                return (
                    "run_command failed: that command writes into a code file, and code is written only by the coding "
                    "model. Nothing was run. Use delegate_coding_task with the file's path and describe the change."
                )
            result = ws.run_command(command, args.get("timeout") or 300)
            if CHECK_COMMAND.search(command):
                if result.startswith("exit code 0"):
                    self._last_check_failure = None
                elif not result.startswith("The user declined"):
                    self._last_check_failure = result[:600]
                    self._check_failure_shown = False
            return result
        raise ValueError(f"unknown tool {tool_name}")


def _summarize(tool_name: str, args: dict) -> str:
    """One line for the activity feed, e.g. `Read src/app.py`."""
    if tool_name == "read_file":
        return str(args.get("path", ""))
    if tool_name == "list_files":
        return " ".join(x for x in (str(args.get("path") or "."), str(args.get("pattern") or "")) if x)
    if tool_name == "search":
        return repr(args.get("pattern", "")) + (f" in {args['path']}" if args.get("path") else "")
    if tool_name in ("remember", "forget"):
        return str(args.get("name", ""))
    if tool_name in ("edit_file", "make_dir", "delete_path"):
        return str(args.get("path", ""))
    if tool_name == "move_path":
        return f"{args.get('source', '')} → {args.get('destination', '')}"
    if tool_name == "run_command":
        return str(args.get("command") or args.get("instructions") or "")
    if tool_name.startswith("desktop_"):
        if tool_name == "desktop_type":
            text = str(args.get("text", ""))
            return (f"{len(text)} characters" + (f" into {args['target']}" if args.get("target") else ""))
        return str(args.get("target") or args.get("keys") or args.get("direction") or ("with screenshot" if args.get("screenshot") else ""))
    return str(args.get("query") or args.get("url") or args.get("instructions") or "")
