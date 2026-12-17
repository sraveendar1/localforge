"""The plan -> delegate -> collect loop. The frontier model (any provider
LiteLLM supports) drives the plan; this loop mechanically executes whatever
tool calls it requests against local models and feeds results back, until
the frontier model stops requesting tools.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field

from wednesday.lazy_litellm import completion, litellm

from wednesday import general_answer
from wednesday import brief, cli_transport, content_blocks, local_transport, memory, model_fit, task_summary
from wednesday.backends.ollama import OllamaBackend
from wednesday.hardware import HardwareProfile, detect_hardware
from wednesday.tools import CHECK_COMMAND as _CHECK_COMMAND
from wednesday.tools import ActivityHooks, DelegateCallback, Dispatcher, build_tool_schemas
from wednesday.tools import _summarize
from wednesday.workspace import Workspace


def _installed_models() -> set[str] | None:
    """Ollama tags on disk, or None if Ollama can't be asked (the dispatcher
    then falls back to plain best-fit selection).
    """
    try:
        return {m["name"] for m in OllamaBackend().list_installed()}
    except Exception:  # noqa: BLE001 - a nice-to-have preference, never a reason to fail the run
        return None


@dataclass
class RunStats:
    """Usage metrics for one `run()` call, to show what delegating to local
    models actually saved versus sending everything through the frontier
    model's API.
    """

    frontier_prompt_tokens: int = 0
    frontier_completion_tokens: int = 0
    frontier_cost_usd: float = 0.0
    local_tokens_generated: int = 0
    # True when the frontier model ran through its own logged-in CLI, so
    # frontier_cost_usd is what pay-per-token billing *would* have cost, not
    # money charged separately -- it came out of the account's subscription.
    frontier_via_subscription: bool = False
    # An "advanced" per-modality delegate target (delegate_target.py) can
    # route coding/docs/general to a paid cloud model instead of a free
    # local one -- tracked apart from local_tokens_generated/frontier_*
    # since it's neither: not local (free) and not the orchestrator.
    delegate_tokens_generated: int = 0
    delegate_cost_usd: float = 0.0
    delegate_notional_cost_usd: float = 0.0
    # The same, split by paid model name (see Dispatcher._note_paid_model).
    delegate_models: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        # What this task did, step by step, for the summary shown after every
        # task (task_summary.py). Deliberately not a dataclass field: asdict()
        # and the usage history would otherwise carry every step around.
        self.log = task_summary.TaskLog()
        # True when the task ended by proposing a plan for the user to approve
        # (plan_gate, below) rather than by doing the work. Also not a field.
        self.plan_pending = False

    @property
    def frontier_total_tokens(self) -> int:
        return self.frontier_prompt_tokens + self.frontier_completion_tokens


@dataclass
class RunResult:
    answer: str
    stats: RunStats = field(default_factory=RunStats)


class OrchestrationError(RuntimeError):
    """Raised when the loop doesn't converge within MAX_ROUNDS. Carries the
    usage stats accumulated up to that point, so a caller can still show the
    user what was actually spent instead of losing that entirely -- a
    non-convergent task still burns real frontier tokens/cost and local
    compute along the way.
    """

    def __init__(self, message: str, stats: RunStats):
        super().__init__(message)
        self.stats = stats


class ImageNotSupportedError(ValueError):
    """Raised by run() before any call is made when an image is attached
    but the current orchestrator can't actually receive it -- an API-key
    call natively supports multimodal content (litellm translates it per
    provider), but the CLI-login and local-orchestrator transports build
    their own flattened-to-text protocol and only understand an image when
    that transport explicitly supports one (see cli_transport.py for
    Claude specifically, and local_transport.py for a vision-capable
    Ollama model). Raising here, rather than silently dropping the image or
    sending a garbled prompt, is the same philosophy as the rest of this
    file: never guess at what an unsupported call would do. Unlike
    OrchestrationError, this is raised before any call is made, so there
    are no usage stats to carry.
    """


# A long task isn't cut off at a fixed step count (reported with a
# screenshot: "did not converge within 40 rounds", then the user had to type
# "continue"). Every CHECKPOINT_EVERY steps the orchestrator is asked to keep
# going if it's making progress or stop and explain if it's stuck, and the
# task carries on by itself -- unless the last stretch achieved nothing new
# (only repeated or failing calls), which wednesday stops on its own.
# MAX_ROUNDS is the hard ceiling behind that.
CHECKPOINT_EVERY = 40
MAX_ROUNDS = 120
# This many steps before MAX_ROUNDS, the orchestrator is told to wrap up, so
# even the ceiling ends with a summary of what's done and what's left.
WRAP_UP_ROUNDS = 3
# An identical tool call that keeps failing is retried at most this many
# times; after that the orchestrator is told to try something else.
MAX_ATTEMPTS_PER_CALL = 3

# read_file/search/list_files, in that order of how often this actually
# fires: re-reading the same file or re-searching the same pattern.
EXPLORE_TOOLS = ("read_file", "search", "list_files")
# Reported (with a screenshot): dozens of read_file/search calls cycling over
# the same handful of files with no edit in between, until the task ran out
# of rounds having made no real progress. `done_calls` only catches an EXACT
# repeat (identical name + args), so re-reading the same file at a different
# offset, or re-searching with a slightly different pattern, was invisible to
# it -- and the checkpoint's own "no progress" check doesn't catch this
# either, since each of those calls is a distinct, successful call and counts
# toward `progress` just like a real edit would. This is a separate, cheap
# counter keyed on the *target* (the path or pattern), not the exact call, so
# it catches exactly the churn the exact-repeat guard can't.
EXPLORE_REPEAT_THRESHOLD = 3

# How many of the most recent tool results to keep in full. Once a task runs
# long enough to accumulate more than this many, older ones are collapsed to
# a short placeholder in place -- otherwise a long task's full history
# (including large generated files) gets resent to the frontier model every
# single round, growing context size and cost unboundedly. The frontier
# model still sees that it made each call (the assistant's tool_calls
# message is never touched), just not the full old result content.
KEEP_RECENT_TOOL_RESULTS = 2  # measured: 4 re-sent ~43% more conversation every round for the same work


def _call_labels(messages: list[dict]) -> dict[str, str]:
    """tool_call_id -> "read_file src/app.py", from the assistant messages'
    own tool calls (API path; the CLI transport's ids aren't unique)."""
    from wednesday.tools import _summarize

    labels = {}
    for m in messages:
        for call in m.get("tool_calls") or []:
            function = call.get("function") or {} if isinstance(call, dict) else {}
            try:
                args = json.loads(function.get("arguments") or "{}")
            except (TypeError, ValueError):
                args = {}
            name = function.get("name") or ""
            summary = _summarize(name, args) if isinstance(args, dict) else ""
            if call.get("id") and name:
                labels[call["id"]] = f"{name} {summary}".strip()[:120]
    return labels


# On an API key the provider caches the unchanged start of each request, and shortening an old result
# changes that start. So there, old results are shortened in batches (once KEEP + COLLAPSE_BATCH are
# kept in full, back down to KEEP), and the requests in between start identically. A CLI login sends the
# conversation as one fresh message each step, uncached, so it shortens every step instead.
COLLAPSE_BATCH = 2  # measured on a 13-step task: lowest cost with caching (2: ~56k, 3: ~62k, 0: ~80k full-price tokens)


def _collapse_batch(frontier_model: str, cli_provider: str | None) -> int:
    return 0 if cli_provider or frontier_model.startswith(local_transport.PREFIXES) else COLLAPSE_BATCH


def _collapse_old_tool_results(messages: list[dict], tool_message_indices: list[int], batch: int = 0) -> None:
    full = [i for i in tool_message_indices if not str(messages[i]["content"]).startswith("[superseded:")]
    if len(full) <= KEEP_RECENT_TOOL_RESULTS + batch:
        return
    excess = len(tool_message_indices) - KEEP_RECENT_TOOL_RESULTS
    if excess <= 0:
        return
    labels = None
    for idx in tool_message_indices[:excess]:
        content = messages[idx]["content"]
        if content.startswith("[superseded:"):
            continue  # already collapsed on a previous round
        # The first line says how the step went ("Updated app.py (+12 -3...)",
        # an error, a decline); keeping it means the orchestrator doesn't
        # re-read or re-delegate just to find out.
        first = content.strip().splitlines()[0][:200] if content.strip() else ""
        if labels is None:
            labels = _call_labels(messages)
        label = labels.get(messages[idx].get("tool_call_id") or "")
        messages[idx]["content"] = (
            f"[superseded: earlier result{f' of {label}' if label else ''}, {len(content)} chars -- "
            "no longer kept in full in context]"
            + (f" It began: {first}" if first else "")
        )


# User-role messages wednesday adds itself, which aren't the user starting
# a new turn: /tell notes and the nudge below. Compaction must not mistake
# them for turn boundaries (it would keep the nudge verbatim and fold the
# real request away).
NOTE_PREFIX = "[Note from the user, added while you were working]: "
STEPS_LEFT_PREFIX = "[wednesday: step limit] "
CHECKPOINT_PREFIX = "[wednesday: checkpoint] "
RECOVERY_PREFIX = "[wednesday: recovery] "
RECOVERY_AFTER_FAILED_ROUNDS = 3  # rounds in a row with only failures before the model is told to diagnose
MAX_RECOVERIES = 3  # per task, so it can never loop on this
RECOVERY_TEXT = (
    "The last few steps all failed (recovery {n} of {of}). Stop retrying variations of the same thing. Find out WHY "
    "with read-only tools (list_files, read_file, search, a status/version command) and name the cause in one sentence. "
    "Then pick a genuinely different way to reach the same result, and once it works go straight back to the user's "
    "original request and the plan. Don't change anything outside this project to work around it (git's global "
    "settings, credentials, system configuration). If the cause is something only the user can fix (a missing login, "
    "token, tool or permission), say exactly what they need to do as your final answer; don't keep trying."
)
COMPLETION_PREFIX = "[wednesday: completion check] "
# --- plan first -----------------------------------------------------------------
#
# Reported: a long task ran with Auto-approve on and nothing said what it was
# going to do. With `plan_gate` (the desktop app passes it) a task that needs
# changes must first end with a plan for the user to approve, whatever the
# approval settings are: Auto-approve skips the per-file prompts, never this.
# Until the plan is approved (`Conversation.plan_approved`) the tools below are
# refused; reading, searching and browsing are fine, so the plan can be grounded.
GATED_TOOLS = frozenset(
    {"delegate_coding_task", "delegate_docs_task", "delegate_general_task", "generate_image",
     "edit_file", "run_command", "make_dir", "move_path", "delete_path"}
)
PLAN_GATE_MAX_HITS = 3  # refused attempts before wednesday presents the plan itself
PLAN_HEADING = "## Proposed plan"
PLAN_FIRST = (
    "\n\nPlan first. The user hasn't approved a plan for this request yet, so you must not change anything: "
    "delegate_*_task, generate_image, edit_file, run_command, make_dir, move_path and delete_path will be refused. "
    "You may read, list, search and browse to understand the project. If the request needs changes or commands, "
    f"finish by replying with the plan as your final answer, starting with the line \"{PLAN_HEADING}\", in this layout:\n"
    f"{PLAN_HEADING}\n**Goal:** one sentence\n**Steps:**\n1. what will be done, which files, and what the local model will write\n"
    "2. ...\n**Checks:** how you will verify it (the test/lint commands)\n**Needs your decision:** open questions "
    "(leave this out if there are none)\n"
    "Keep it short and in plain English. Don't build anything: the user will approve it or ask for changes, and "
    "then you build. If the request is only a question, or needs no changes, just answer it.\n"
    "Mark a step that needs nothing from the steps before it (for example documentation that only describes the "
    "plan, or a separate file) by ending it with \"[independent]\"; independent steps may be built side by side.\n"
    "This is not a permissions problem: once the plan is approved you can change files. Never tell the user you "
    "can't write files or need permission; propose the plan instead."
)
# A planner running on this computer (an open-weight model through Ollama). The general prompt is
# written for a paid model ("you are the expensive model..."); a small local model took "the
# orchestrator has no write_file" to mean it couldn't change anything and told the user it lacked
# permission (reported with screenshots). This says plainly how files get written.
LOCAL_PLANNER_NOTE = (
    "\n\nYou are running on this computer as an open-weight model. How you get things done:\n"
    "- You can create and change files. The way to do it is delegate_coding_task or delegate_docs_task with a "
    "`path`: that call writes the file. Wednesday shows the change to the user (or Auto-approve allows it); "
    "that is the permission, so never say you lack write access.\n"
    "- Work in small steps: one file or one change per call. Read only what you need.\n"
    "- Every reply is ONE JSON object: {\"tool_calls\": [...]} or {\"final_answer\": \"...\"}. No other text.\n"
    "- If a tool result says something failed, change your approach; don't repeat the same call."
)
_PLAN_MARKER = re.compile(r"^\s*[#*\s]*proposed plan", re.I)
MAX_EMPTY_REPLIES = 2
EMPTY_NUDGE = (
    "[Wednesday] Your last reply had no tool call and no answer, so nothing happened. Make the next tool call, or "
    "give your final answer."
)
NUDGE = (
    "You said what you'll do but didn't call any tool, so nothing happened. "
    "Do it now with the tools, or if no action is needed, give your final answer."
)

# An answer that only announces work ("I will create...", "Let me write...").
_PROMISE = re.compile(r"\b(I will|I'll|I am going to|I'm going to|Let me)\s+(now\s+)?(create|write|add|make|build|update|edit|run|fix|generate|implement|set up|delegate)\b", re.I)


# --- is the task actually done? ---------------------------------------------------
#
# Reported: "if there is an issue, the overall process stops, so I need some
# check/loop to ensure the task is completed". A final answer used to end the
# task whatever state it was in: plan items undone, code changed but never
# checked, or an error the orchestrator chose not to work around. Now the
# final answer is checked first, and anything missing goes back to the
# orchestrator -- at most MAX_COMPLETION_CHECKS times, so it can't loop.

MAX_COMPLETION_CHECKS = 3
_CHANGED = ("Created ", "Updated ", "Deleted ", "Moved ")
# A command that checks work: tests, linters, type checkers, builds.
_GAVE_UP = re.compile(
    r"\b(couldn'?t|could not|can'?t|cannot|unable to|wasn'?t able|weren'?t able|failed to|gave up|"
    r"blocked|not (?:yet )?(?:done|finished|complete|implemented|working))\b",
    re.I,
)


# Steps that change the project's folders, not file contents: nothing to run or read back afterwards.
_NOTHING_TO_CHECK = {"make_dir", "move_path", "delete_path"}


@dataclass
class _Progress:
    """What this task has done, for the completion check."""

    changed_at: int = 0  # step of the last file change
    checked_at: int = 0  # step of the last check (a test/lint/build run, or reading a changed file back)
    changed: set[str] = field(default_factory=set)
    todos: list[dict] | None = None
    checks: int = 0  # completion checks sent so far
    check_asked_at: int = 0  # the change the "check your changes" request was last made for
    asked_to_unblock: bool = False

    def note(self, name: str, args: dict, result: str, step: int) -> None:
        text = (result or "").strip()
        if name == "update_todos":
            self.todos = [t for t in args.get("todos") or [] if isinstance(t, dict)]
        elif name == "generate_image" and text.startswith(_CHANGED):
            pass  # a picture can't be run or read back, so it isn't an unchecked change the orchestrator must go verify
        elif name in _NOTHING_TO_CHECK and text.startswith(_CHANGED):
            pass  # a folder made, moved or deleted has no contents to test or read back (it looped: "create a folder")
        elif text.startswith(_CHANGED):
            self.changed_at = step
            self.changed.add(str(args.get("path") or args.get("destination") or args.get("source") or ""))
        elif name == "run_command" and _CHECK_COMMAND.search(str(args.get("command") or "")):
            self.checked_at = step  # ran it (passing or not: the orchestrator saw the result), or the user declined
        elif name in ("read_file", "list_files") and str(args.get("path") or "") in self.changed:
            self.checked_at = step


def _completion_gaps(progress: _Progress, answer: str, brief_text: str, check_command: str | None = None) -> str | None:
    """What's missing before this answer can end the task, or None."""
    gaps = []
    open_items = [t.get("content", "") for t in progress.todos or [] if t.get("status") != "completed"]
    if open_items:
        gaps.append(
            "Your plan still has unfinished items:\n" + "\n".join(f"- {item}" for item in open_items[:8])
            + "\nFinish them (and mark them completed with update_todos), or say why one can't be done."
        )
    if progress.changed_at > progress.checked_at and progress.check_asked_at < progress.changed_at:
        # Asked once per change: if the orchestrator then says there's nothing to run, that answer
        # stands, instead of sending it back again and again (seen live with a local planner).
        progress.check_asked_at = progress.changed_at
        how = _definition_of_done(brief_text) or (f"`{check_command}`" if check_command else "")
        gaps.append(
            "You changed files but haven't checked them since: "
            + ", ".join(sorted(p for p in progress.changed if p)[:6])
            + ". Run the project's tests or checks"
            + (f" ({'from AGENTS.md: ' if _definition_of_done(brief_text) else 'this project: '}{how})" if how else "")
            + ", or if it has none, read back the parts that matter. Fix anything that fails."
        )
    if not progress.asked_to_unblock and _GAVE_UP.search(answer or ""):
        progress.asked_to_unblock = True
        gaps.append(
            "Your answer says something isn't done or didn't work. If there's another way to get it done -- "
            "fix the error, smaller steps, clearer instructions to the local model, a different approach -- do "
            "that now. If it truly needs the user (a decision, credentials, access), finish and say exactly what "
            "they need to do."
        )
    if not gaps:
        return None
    return (
        COMPLETION_PREFIX
        + "Before you finish, the task isn't complete yet:\n\n"
        + "\n\n".join(gaps)
        + "\n\nThen give your final answer. (If the user declined something, don't retry it; say so.)"
    )


def _definition_of_done(brief_text: str) -> str:
    """The brief's check commands, from its "Definition of done" section, or
    "Running and testing" in an older brief."""
    from wednesday import brief as brief_module

    return " ".join(brief_module.section(brief_text, ("definition of done", "running and testing")).split())[:300]


def _complete_streaming(frontier_model: str, messages: list[dict], tools: list[dict], on_text) -> object:
    """API-key path, streamed: native tool calling, so text deltas are the
    model's own words and go straight to `on_text`; the chunks are then
    reassembled into one ordinary response (tool calls, usage and all)."""
    chunks = []
    for chunk in completion(
        model=frontier_model, messages=messages, tools=tools, stream=True, stream_options={"include_usage": True}
    ):
        chunks.append(chunk)
        choices = getattr(chunk, "choices", None) or []
        text = getattr(getattr(choices[0], "delta", None), "content", None) if choices else None
        if text:
            on_text(text)
    return litellm.stream_chunk_builder(chunks, messages=messages)


_FAILURE = re.compile(r"^(\[WARNING:|Error running |\S+ (failed|is missing the required argument|got bad arguments)\b)")


def _failure_in(result: str) -> str | None:
    """The error in a tool result the dispatcher reported as text, or None
    if the step worked. (Declines by the user aren't failures: retrying the
    same thing would just ask again.)"""
    first = (result or "").strip().splitlines()[0] if (result or "").strip() else ""
    return first if _FAILURE.match(first) else None


def _canonical_args(arguments: str | None) -> str:
    """Tool-call arguments in a stable form, so the same call is recognised
    regardless of key order or whitespace."""
    try:
        return json.dumps(json.loads(arguments or "{}"), sort_keys=True)
    except (TypeError, ValueError):
        return str(arguments)


def _record_frontier_usage(response, stats: RunStats) -> None:
    usage = getattr(response, "usage", None)
    if usage is not None:
        stats.frontier_prompt_tokens += getattr(usage, "prompt_tokens", 0) or 0
        stats.frontier_completion_tokens += getattr(usage, "completion_tokens", 0) or 0

    # A CLI-transport response reports what it *would* have cost; an API
    # response has to be priced by LiteLLM. Checked by type, not by probing
    # for an attribute -- duck-typing here misfires on anything that
    # auto-creates attributes (mocks, proxies) and silently mis-bills.
    if isinstance(response, cli_transport.CLIResponse):
        if not response.local:
            stats.frontier_cost_usd += response.notional_cost_usd or 0.0
            stats.frontier_via_subscription = True
        return

    try:
        cost = litellm.completion_cost(completion_response=response)
    except Exception:  # noqa: BLE001 - cost is a nice-to-have metric, never worth failing the run over
        cost = 0.0
    stats.frontier_cost_usd += cost or 0.0


# A request spoken in listen mode (reported: "are you able to hear me" got "I cannot speak", and replies to
# "play a song" were read out at length; asked for: "it should just say playing song").
VOICE_NOTE = """

This request was SPOKEN: the user is talking to you through Wednesday's listen mode. Their speech is transcribed for you, and the first line of your final answer is read aloud to them. So you can hear them and you do answer out loud -- never say you can't hear, listen or speak.
Start your final answer with ONE short spoken line of at most 8 words that says the result, for example "Playing Watermelon Sugar High." or "Yes, I can hear you." or "Done, the file is saved." Anything else goes on the lines after it (shown on screen, not read)."""

GENERAL_TOOLS = {"web_search", "fetch_url", "remember", "forget"}


def _tool_name(schema: dict) -> str:
    return str((schema.get("function") or schema).get("name", ""))


# General mode is a chatbot (asked for: "in general mode I want it to behave like a bot"): it talks and answers
# itself. Its only tools are GENERAL_TOOLS: looking things up, remembering, and the desktop when that is on.
GENERAL_PROMPT = """You are Wednesday, a friendly assistant the user chats with, like a chatbot. This is General mode: a conversation, not a software project.
- Talk naturally and answer yourself, directly and briefly: plain language, a few short sentences or bullets, no preamble, no repeating the question, no summary of steps.
- You remember this conversation. Use `remember` for lasting preferences the user states.
- For current facts (news, weather, prices, scores), use web_search and fetch_url, and say where the answer came from. Don't guess at what you could look up.
- If desktop tools are listed, you can work the user's apps (open an app, play music, click, type). If they aren't, and the user asks you to do something on the computer, say in one sentence that desktop control is off and can be switched on in Connectors → This computer.
- Ask one short question only when the request is genuinely unclear; otherwise just answer."""


SYSTEM_PROMPT = """You are the orchestrator inside Wednesday, a coding harness in the user's terminal, working in their project folder. You plan, investigate and review; local open-weight models running on the user's machine write the code and docs.

Your job has four parts: plan the work, delegate the writing to local models, validate what they produce (read the parts that matter, run the tests), and reconcile -- when a result is wrong, work out why and re-delegate with sharper instructions, or fix a few lines yourself with edit_file. The finished work must be as good as if you had written all of it yourself; the savings come from who types it, never from accepting less.

You are the expensive model; the local models are free. Every token you read or write costs money, so your job is to decide and direct, not to do the work:
- Never write code (or whole documents) yourself -- not in edit_file, not inside `instructions`. Describe what's needed and let the local model write it. A spec that already contains the code wastes the local model and doubles your cost.
- Don't read files just to pass their contents along. Name them in `context_files` and Wednesday hands them to the local model directly. To understand a large file or module, ask a local model to summarize it (delegate_general_task with context_files) rather than reading it all yourself.
- Keep `instructions` short: the goal, the constraints, names and interfaces that matter. Read a file yourself only to make a decision or to check a result.

How to work:
- Do only what the user asked. If the message is a greeting, a question, or a chat, just answer it -- don't create, change or run anything unless they asked for that.
- Investigate before changing anything: list_files, search and read_file show you the project. Never guess at code you haven't read.
- To create a file or change code, call delegate_coding_task (or delegate_docs_task) with a `path`. The local model writes that file's complete new contents; Wednesday shows the user a diff and asks before saving. The local model sees only your instructions, the current file, and any `context_files` -- no conversation, no internet -- so give it what it needs through those (and any facts you looked up), not by pasting.
- generate_image (present only when the user has chosen a paid image model) makes a picture and saves it to a path. It costs money per image, so use it only for images the task actually needs, and describe the picture; you never see it.
- edit_file is only for small fix-ups (a few lines), e.g. correcting a local model's mistake. Don't write whole files or features yourself.
- make_dir, move_path and delete_path create folders, move/rename, and delete. The user has trusted this folder, and still approves each change; only delete what the task needs.
- run_command runs shell commands in the project (git clone, tests, installs, builds); the user approves each one. Run the tests after changes when the project has them. Don't use it to look at files (cat, ls, grep, find): read_file, list_files and search do that without an approval prompt. Paths are relative to the project folder; don't cd elsewhere.
- Earlier tool results are shortened to one line as the task goes on ("[superseded: earlier result of read_file x ...]"). Note what you learn as you go; re-read something only if you actually need its details again.
- The local models have no internet access. When the task needs anything current or external -- library docs, API details, versions, a URL the user mentioned -- use web_search and fetch_url yourself and pass the relevant facts along.
- For any task with more than two steps, call update_todos first with your plan, and update it as steps complete.
- scratchpad/ is this session's private temp folder, outside the project and git, deleted when the session ends. Use it for pseudo-code, plans, experiments and drafts: delegate with a path like scratchpad/draft.py (no approval needed there), review it, then move_path it to its real location, which shows the user the diff for approval.
- Memory: facts remembered from earlier sessions in this project are listed below. When the user tells you to remember something, or states a lasting preference or correction, save it with remember (type user, feedback, project or reference); use forget when a memory turns out wrong. Don't save things that are obvious from the code or only matter today.
- This is an ongoing conversation: the user's earlier messages and your earlier work are above, and older turns may be condensed into a session-memory note.
- If the user declines a change or command, don't retry it unchanged; ask or adjust.
- When a step fails (a delegation errors, a local model stalls or returns junk, a command exits non-zero), don't stop at the first error. Read the error and work out the cause, then unblock it: retry once if it looks transient, give the local model smaller or clearer instructions, split the work, try a different tool, or check the situation first (read_file, list_files, run_command). If the same thing still fails after a couple of different attempts, stop and tell the user plainly what is blocked, what you tried, and what they could do.
- Definition of done: before your final answer, make sure the work is complete -- every item of your plan done, and changed code checked with the project's tests or checks (the brief's "Definition of done" says which). Wednesday checks this and sends you back if something's missing.
- Finish briefly: one to three plain sentences on the outcome and anything left for the user. Don't list the files you changed or the commands you ran, and don't repeat earlier messages: Wednesday shows those in its own summary.

Local models occasionally produce bad results: empty output, a refusal, something far too short for what was asked, or content that doesn't actually satisfy the subtask. Do not accept a delegated result at face value -- check it against what you asked for before using it (read_file the written file when it matters). If a result is prefixed with [WARNING: ...], that is an automated flag that something looked wrong; treat it with extra scrutiny. If a result is clearly bad, delegate that subtask again with more specific or simpler instructions rather than passing the bad result through. If you've retried and still can't get a usable result, say so plainly in your final answer instead of presenting a broken result as if it were fine."""


@dataclass
class Conversation:
    """One session's history, kept across the user's messages so the
    orchestrator has context the way Claude Code does. `memory` is the
    local-model-maintained summary of turns that were compacted away.
    """

    messages: list[dict] = field(default_factory=list)
    tool_indices: list[int] = field(default_factory=list)
    memory: str = ""
    project_snapshot: str = ""
    facts: str = ""
    brief: str = ""  # the project brief (AGENTS.md), if the project has one
    last_progress: _Progress | None = None  # what the most recent task did, for open-work tracking if it stops
    plan_required: bool = False  # set by run(): this turn must end in a plan before anything is changed
    mode: str = "project"  # "general": a plain assistant (GENERAL_PROMPT), no project focus, no plan or checks
    plan_approved: bool = False  # the user approved the plan just proposed; the next run may build
    local_planner: bool = False  # set by run(): the planner is an open-weight model on this computer
    check_command: str | None = None  # set by run(): how this project runs its tests (checks.detect)
    voice: bool = False  # set by the app for a request spoken in listen mode (VOICE_NOTE)

    def system_message(self) -> dict:
        project = self.mode != "general"  # General mode: no project snapshot, brief or plan step
        content = SYSTEM_PROMPT if project else GENERAL_PROMPT
        if project and self.project_snapshot:
            content += "\n\n" + self.project_snapshot
        if project and self.brief:
            content += "\n\nProject brief (from the project itself; trust it over guesswork, and say so if it's wrong):\n" + self.brief
        if self.local_planner and project:
            content += LOCAL_PLANNER_NOTE
        if self.voice:
            content += VOICE_NOTE
        from wednesday import computer

        if computer.enabled():
            content += computer.SYSTEM_NOTE
        if project and self.plan_required:
            content += PLAN_FIRST
        if self.facts:
            content += "\n\nRemembered for this project:\n" + self.facts
        if self.memory:
            content += "\n\nSession memory (condensed earlier turns, kept by a local model):\n" + self.memory
        return {"role": "system", "content": content}

    def chars(self) -> int:
        return sum(len(str(m.get("content") or "")) for m in self.messages)

    def reindex_tools(self) -> None:
        self.tool_indices = [i for i, m in enumerate(self.messages) if m.get("role") == "tool"]


def _check_image_support(frontier_model: str, cli_provider: str | None) -> None:
    """Raises ImageNotSupportedError up front, before any call is made, if
    this orchestrator can't actually take an image -- see run()'s
    docstring and ImageNotSupportedError for why this isn't just silently
    ignored."""
    if frontier_model.startswith(local_transport.PREFIXES):
        if not local_transport.supports_vision(frontier_model):
            raise ImageNotSupportedError(
                f"{frontier_model} isn't a vision-capable local model, so it can't see an attached image. "
                "Switch to a vision-capable local model (e.g. llava), or use an API-key/CLI-login orchestrator."
            )
        return
    if cli_provider and cli_provider != "anthropic":
        raise ImageNotSupportedError(
            f"Image attachments aren't supported yet with the {cli_provider} CLI login. "
            "Use an API key, switch to Claude's CLI login, or remove the attachment."
        )
    # cli_provider == "anthropic", or a plain API-key call: both supported.


def run(
    task: str,
    frontier_model: str,
    hardware: HardwareProfile | None = None,
    on_delegate: DelegateCallback | None = None,
    cli_provider: str | None = None,
    hooks: ActivityHooks | None = None,
    conversation: Conversation | None = None,
    workspace: Workspace | None = None,
    image: dict | None = None,
    plan_gate: bool = False,
) -> RunResult:
    """Run one user message to completion: the frontier model investigates,
    delegates writing to local models, and answers.

    `frontier_model` is any LiteLLM model string, e.g. "claude-opus-5",
    "gpt-5", or "ollama/llama3.1:70b" to self-host the orchestrator too.

    `cli_provider`, if given (e.g. "anthropic"), routes the frontier turns
    through that provider's own logged-in CLI instead of an API key -- see
    cli_transport. The loop below is identical either way.

    `conversation` carries history across calls (the interactive session
    passes the same one every time); without it each call starts fresh.
    `workspace` is the project folder the file/command tools act on.
    `hooks` lets the caller show activity live.

    `plan_gate`: a request that needs changes must first end with a proposed
    plan (`stats.plan_pending` is then True) and nothing is changed until the
    caller sets `conversation.plan_approved` for the next run.

    `image`, if given (`{"mime_type": ..., "data": <base64>}`), is attached
    to this turn's user message for a vision-capable orchestrator. An
    API-key call supports this natively (LiteLLM translates the same
    content-block shape per provider); CLI-login only for Claude
    specifically (cli_transport.py); local only for a vision-capable
    Ollama model (local_transport.py). Anything else raises
    ImageNotSupportedError before any call is made, rather than silently
    dropping the image or sending a transport a shape it can't handle.

    Returns a `RunResult` with the final answer and usage metrics (frontier
    tokens/cost actually spent, and tokens local models generated instead --
    the latter never touched the frontier API at all).
    """
    if image is not None:
        _check_image_support(frontier_model, cli_provider)
    hardware = hardware if hardware is not None else detect_hardware()
    # A model chosen for this project that can't run on this machine (its
    # settings copied from a bigger one, a disk that has since filled) is
    # refused up front, with the reason, before anything is spent or changed.
    if problems := model_fit.preflight(frontier_model, hardware):
        raise model_fit.ModelNotUsable("\n".join(problems) + "\nNothing was run.")
    hooks = hooks or ActivityHooks()
    conversation = conversation if conversation is not None else Conversation()
    installed = _installed_models()
    dispatcher = Dispatcher(hardware, installed=installed, hooks=hooks, workspace=workspace)
    tools = build_tool_schemas(hardware, dispatcher.catalog, installed)
    if conversation.mode == "general":  # a chatbot: look things up, remember, and the desktop when it's on
        tools = [t for t in tools if _tool_name(t) in GENERAL_TOOLS or _tool_name(t).startswith("desktop_")]
    stats = RunStats()

    if workspace is not None:
        if not conversation.project_snapshot:
            conversation.project_snapshot = workspace.snapshot()
        conversation.facts = memory.facts_for_prompt(workspace.root)  # may have changed via remember/forget
        conversation.brief = brief.brief_for_prompt(workspace.root)  # may have been written/edited since
    compact_at = memory.COMPACT_AT_CHARS_LOCAL if frontier_model.startswith(local_transport.PREFIXES) else memory.COMPACT_AT_CHARS
    if conversation.chars() > compact_at:
        memory.compact(conversation, dispatcher, hooks)
    conversation.plan_required = bool(plan_gate and not conversation.plan_approved)
    conversation.local_planner = frontier_model.startswith(local_transport.PREFIXES)
    if workspace is not None:
        from wednesday import checks

        conversation.check_command = checks.detect(workspace.root)
    if not conversation.messages:
        conversation.messages.append(conversation.system_message())
    else:
        conversation.messages[0] = conversation.system_message()
    conversation.messages.append({"role": "user", "content": content_blocks.user_content(task, image)})
    messages = conversation.messages

    turn_start = len(messages) - 1  # index of this turn's user message
    # A plain question goes to the local General model first; it declines when the planner is needed.
    if image is None and (local := general_answer.answer(task, conversation, dispatcher)) is not None:
        text, model, tokens = local
        answer_text = f"{text}\n\n_Answered by {model}, your General model (local, free). Say “look into it” for a deeper answer._"
        messages.append({"role": "assistant", "content": answer_text})
        stats.local_tokens_generated += tokens
        if hooks.on_tool is not None:
            hooks.on_tool("answer", f"answered by {model} (General model)")
        return RunResult(answer=answer_text, stats=stats)
    try:
        result = _loop(frontier_model, cli_provider, hooks, conversation, messages, tools, dispatcher, stats, on_delegate)
    except KeyboardInterrupt:
        # Ctrl+C: stop this task only. Drop its half-finished steps (an
        # assistant tool call without its result would make the next request
        # invalid) and note that it was stopped, so the conversation stays usable.
        del messages[turn_start + 1 :]
        messages.append({"role": "assistant", "content": "(The user stopped this task before it finished.)"})
        conversation.reindex_tools()
        _copy_dispatch_stats(stats, dispatcher)
        _remember_if_unfinished(workspace, task, "the user stopped it", conversation.last_progress)
        raise TaskCancelled(stats) from None
    except OrchestrationError:
        _remember_if_unfinished(workspace, task, "it didn't finish in time", conversation.last_progress)
        raise
    except cli_transport.CLINotAvailableError as exc:
        # A CLI failure mid-task (a usage limit given up on, a dropped
        # login, ...) used to skip both open-work saving and usage
        # accounting entirely -- the raise happens before any tool_calls
        # for the round in progress are appended, so messages are already
        # in a consistent state and need no trimming, unlike Ctrl+C.
        _copy_dispatch_stats(stats, dispatcher)
        exc.stats = stats
        why = "it hit a usage limit" if isinstance(exc, cli_transport.UsageLimitError) else "the orchestrator's CLI failed"
        _remember_if_unfinished(workspace, task, why, conversation.last_progress)
        raise
    except Exception as exc:
        # Any other failure (a bad key, a network error, a bug) also carries
        # the stats -- and with them the step log -- so the caller can still
        # say what the task got done before it broke.
        _copy_dispatch_stats(stats, dispatcher)
        if getattr(exc, "stats", None) is None:
            try:
                exc.stats = stats
            except Exception:  # noqa: BLE001, S110 - an exception type that refuses attributes just goes without
                pass
        raise
    else:
        if workspace is not None:
            memory.clear_open_work(workspace.root, task)  # done (or the user will see it in the answer, not silently)
        return result


def _remember_if_unfinished(workspace, task: str, why: str, progress: _Progress | None) -> None:
    """A task that stops before it's done is saved, not left to a summary a
    small model might drop (reported: "if there's an issue the process
    stops, so I need some check/loop to ensure the task is completed").
    The next session offers to continue it (see cli._offer_open_work_at_start)."""
    if workspace is None:
        return
    open_items, unchecked = _open_items_and_unchecked(progress)
    try:
        memory.save_open_work(workspace.root, task, why, open_items, unchecked)
    except Exception:  # noqa: BLE001, S110 - best-effort; never worth failing the stop/error path over
        pass


CACHE_POINT = {"type": "ephemeral"}


def with_cache_points(model: str, messages: list[dict]) -> list[dict]:
    """Prompt caching for an Anthropic orchestrator on an API key (reported: "token usage is very high
    when using paid models"). Every round re-sends the tools, the system message and the whole
    conversation; marked like this, Anthropic bills what it has already seen at about a tenth of the
    input price: one cache point after the system message (the tools and instructions, the same all
    task long) and one on the newest message (so next round, everything up to here is a cache hit).
    Returns a copy: the conversation itself is never changed. Other providers are left alone (OpenAI
    and Gemini cache a repeated prefix by themselves); a CLI login caches on its own side."""
    try:
        import litellm

        if litellm.get_llm_provider(model)[1] != "anthropic":
            return messages
    except Exception:  # noqa: BLE001 - an unknown model: send it exactly as it was
        return messages
    marked = [dict(m) for m in messages]
    first = marked[0] if marked else None
    if first and first.get("role") == "system" and isinstance(first.get("content"), str) and first["content"]:
        first["content"] = [{"type": "text", "text": first["content"], "cache_control": CACHE_POINT}]
    for msg in reversed(marked[1:]):
        content = msg.get("content")
        if msg.get("role") == "tool":
            msg["cache_control"] = CACHE_POINT
            break
        if msg.get("role") == "user" and isinstance(content, str) and content:
            msg["content"] = [{"type": "text", "text": content, "cache_control": CACHE_POINT}]
            break
        if msg.get("role") == "user" and isinstance(content, list) and content and isinstance(content[-1], dict):
            msg["content"] = [*content[:-1], {**content[-1], "cache_control": CACHE_POINT}]
            break
    return marked


def _call_frontier(orchestrator: dict, hooks, messages, tools, log=None):
    """One orchestrator turn.

    Retried once if the failure looks transient (a dropped connection, a
    server hiccup, an intermittent CLI exit). A usage limit is different:
    the work so far is fine, the account just can't be used right now, so
    `hooks.on_limit` decides -- wait for the reset and retry, switch to
    another orchestrator (`orchestrator` is updated in place, so the task
    carries on from exactly where it stopped), or give up. Sign-in problems
    and missing tools are still raised straight away.
    """
    attempt = 0
    while True:
        attempt += 1
        try:
            model, cli_provider = orchestrator["model"], orchestrator["provider"]
            on_text = hooks.on_answer_text
            if model.startswith(local_transport.PREFIXES):
                # An open-weight orchestrator on this machine: straight to Ollama,
                # never through a provider CLI, whatever else is configured.
                return local_transport.complete(model, messages, tools, on_text=on_text)
            if cli_provider:
                return cli_transport.complete(cli_provider, messages, tools, model=model, on_text=on_text)
            api_messages = with_cache_points(model, messages)
            if on_text is not None:
                return _complete_streaming(model, api_messages, tools, on_text)
            return completion(model=model, messages=api_messages, tools=tools)
        except Exception as exc:  # noqa: BLE001 - classified below
            limit = _as_usage_limit(exc, orchestrator)
            if limit is not None and hooks.on_limit is not None:
                decision = hooks.on_limit(limit)
                if log is not None and decision:
                    log.note("the orchestrator hit a usage limit" + (" and switched model" if isinstance(decision, tuple) else "; waited for it to reset"))
                if decision == "retry":
                    attempt = 0  # a fresh start after the wait, not a retry of a broken call
                    continue
                if isinstance(decision, tuple) and decision and decision[0] == "switch":
                    _, orchestrator["model"], orchestrator["provider"] = decision
                    attempt = 0
                    continue
                raise limit from None
            if limit is not None or attempt >= MAX_FRONTIER_ATTEMPTS or not _is_transient(exc):
                raise
            if log is not None:
                log.note(f"an orchestrator call failed ({str(exc)[:120]}) and was retried")
            if hooks.on_tool is not None:
                left = MAX_FRONTIER_ATTEMPTS - attempt
                hooks.on_tool("retry", f"the orchestrator call failed ({str(exc)[:120]}); retrying ({left} more {'try' if left == 1 else 'tries'})")
            time.sleep(RETRY_DELAY_SECONDS * 3 ** (attempt - 1))  # 2s, then 6s: a blip usually clears


def _as_usage_limit(exc: Exception, orchestrator: dict) -> cli_transport.UsageLimitError | None:
    """The same failure arrives differently per transport: a typed error from
    the CLI transport, a RateLimitError from LiteLLM, or just a message."""
    if isinstance(exc, cli_transport.UsageLimitError):
        return exc
    if isinstance(exc, cli_transport.CLINotAvailableError) and not cli_transport.looks_like_limit(str(exc)):
        return None
    text = str(exc)
    if type(exc).__name__ in ("RateLimitError", "BudgetExceededError") or cli_transport.looks_like_limit(text):
        return cli_transport.UsageLimitError(
            text, provider=orchestrator.get("provider") or "", reset_at=cli_transport.parse_reset_time(text)
        )
    return None


RETRY_DELAY_SECONDS = 2.0
# A transient orchestrator failure (a dropped connection, an intermittent CLI
# exit) is tried this many times in all before the task stops.
MAX_FRONTIER_ATTEMPTS = 3
_PERMANENT = ("limit", "quota", "spend", "credit", "billing", "log in", "login", "logged", "auth", "api key",
              "unauthorized", "forbidden", "not installed", "is required", "not running", "invalid", "not found")
_TRANSIENT_TYPES = {"APIConnectionError", "Timeout", "InternalServerError", "ServiceUnavailableError", "APIError",
                    "TimeoutExpired", "ConnectError", "ReadTimeout", "RemoteProtocolError"}


def _is_transient(exc: Exception) -> bool:
    text = str(exc).lower()
    if any(marker in text for marker in _PERMANENT):
        return False
    if isinstance(exc, (cli_transport.CLINotAvailableError, local_transport.LocalOrchestratorError)):
        return True  # e.g. "claude exited 1: ..." with no sign of a limit or sign-in problem
    return type(exc).__name__ in _TRANSIENT_TYPES


def _copy_dispatch_stats(stats: RunStats, dispatcher) -> None:
    """Pulls every usage counter the dispatcher accumulated onto `stats`,
    win or lose -- a task that used real local compute or paid-delegate
    calls before failing/being cancelled still spent them. getattr-guarded:
    plenty of tests stand in a hand-rolled Dispatcher-like stub that only
    ever had local_tokens_generated, from before delegate targets existed."""
    stats.local_tokens_generated = dispatcher.local_tokens_generated
    stats.delegate_tokens_generated = getattr(dispatcher, "delegate_tokens_generated", 0)
    stats.delegate_cost_usd = getattr(dispatcher, "delegate_cost_usd", 0.0)
    stats.delegate_notional_cost_usd = getattr(dispatcher, "delegate_notional_cost_usd", 0.0)
    stats.delegate_models = dict(getattr(dispatcher, "delegate_models", {}) or {})


class TaskCancelled(Exception):
    """The user pressed Ctrl+C during a task. Carries the usage spent so far."""

    def __init__(self, stats: RunStats):
        super().__init__("Task stopped by the user.")
        self.stats = stats


def _loop(frontier_model, cli_provider, hooks, conversation, messages, tools, dispatcher, stats, on_delegate) -> RunResult:
    def _finish() -> None:
        _copy_dispatch_stats(stats, dispatcher)

    gate = conversation.plan_required  # no change before the user approves a plan
    gate_hits = 0

    # Identical tool calls already made in this task -> their result. Small
    # local orchestrators loop, re-issuing the same call after it succeeded
    # (seen live: one file delegated three times); re-running it wastes a
    # local generation and, for writes, another approval prompt.
    orchestrator = {"model": frontier_model, "provider": cli_provider}
    done_calls: dict[tuple[str, str], str] = {}  # successful calls only
    failures: dict[tuple[str, str], int] = {}  # failed attempts per identical call
    empty_replies = 0
    fail_streak = 0  # rounds in a row where every step that ran failed
    recoveries = 0  # how many times this task has been told to step back and diagnose
    last_error: dict[tuple[str, str], str] = {}
    explore_counts: dict[str, int] = {}  # "read_file:src/x.py" -> times explored since the last real change
    used_tools = nudged = False
    progress = 0  # new, successful steps since the last checkpoint
    task = _Progress()
    conversation.last_progress = task  # visible to run() if this task stops before finishing

    for round_number in range(1, MAX_ROUNDS + 1):
        if hooks.on_frontier is not None:
            hooks.on_frontier(round_number)
        for note in hooks.poll_notes() if hooks.poll_notes is not None else []:
            messages.append({"role": "user", "content": NOTE_PREFIX + note})
        if round_number == MAX_ROUNDS - WRAP_UP_ROUNDS + 1:
            messages.append(
                {
                    "role": "user",
                    "content": STEPS_LEFT_PREFIX + f"You have {WRAP_UP_ROUNDS} steps left in this task. Finish the step "
                    "you're on, then give your final answer: what's done, what isn't, and what to do next. "
                    "The user can say \"continue\" to carry on from there.",
                }
            )
        response = _call_frontier(orchestrator, hooks, messages, tools, stats.log)
        frontier_model = orchestrator["model"]  # may have been switched while waiting out a limit
        _record_frontier_usage(response, stats)
        message = response.choices[0].message
        messages.append(message.model_dump())

        if not message.tool_calls:
            if not (message.content or "").strip() and empty_replies < MAX_EMPTY_REPLIES:
                empty_replies += 1
                messages.append({"role": "user", "content": EMPTY_NUDGE})
                conversation.tool_indices.append(len(messages) - 1)
                continue
            if not used_tools and not nudged and _PROMISE.search(message.content or ""):
                # "Okay, I will create hello.py." with no tool call, then
                # nothing -- small local orchestrators do this (seen live with
                # gemma3:4b). Ask once to actually do it, or to just answer.
                nudged = True
                messages.append({"role": "user", "content": NUDGE})
                continue
            if gate and (gate_hits or _PLAN_MARKER.match(message.content or "")):
                stats.plan_pending = True
                answer = message.content or ""
                if not _PLAN_MARKER.match(answer):
                    answer = f"{PLAN_HEADING}\n\n{answer}"
                _finish()
                return RunResult(answer=answer, stats=stats)
            if conversation.mode != "general" and task.checks < MAX_COMPLETION_CHECKS and (gaps := _completion_gaps(task, message.content or "", conversation.brief, conversation.check_command)):
                task.checks += 1
                if hooks.on_tool is not None:
                    hooks.on_tool("check", "the task isn't finished yet; sending the orchestrator back to it")
                messages.append({"role": "user", "content": gaps})
                continue
            _finish()
            return RunResult(answer=message.content or "", stats=stats)
        used_tools = True

        failed_before = sum(failures.values())
        done_before = len(done_calls)
        for call in message.tool_calls:
            name = call.function.name
            key = (name, _canonical_args(call.function.arguments))
            if gate and name in GATED_TOOLS:
                gate_hits += 1
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": f"Not run yet: {name} changes things, and this request's plan isn't approved yet. "
                        "This is not a permissions problem: you can make this change once the plan is approved. "
                        f"Now reply with the plan as your final answer, starting with \"{PLAN_HEADING}\". Nothing was changed.",
                    }
                )
                conversation.tool_indices.append(len(messages) - 1)
                continue
            if key in done_calls and name != "update_todos":
                result = (
                    f"You already made this exact {name} call in this task and it succeeded; it was not run again. "
                    f"Its result was:\n{done_calls[key][:1500]}\n\nDon't repeat it: do the next step, or give your final answer."
                )
            elif failures.get(key, 0) >= MAX_ATTEMPTS_PER_CALL:
                result = (
                    f"This exact {name} call has already failed {failures[key]} times (last error: {last_error[key]}). "
                    "It was not run again. Take a different approach: change the instructions (smaller scope, "
                    "clearer), use another tool, check the situation first (read_file, list_files, run_command), "
                    "or tell the user what's blocking and what you tried."
                )
            else:
                args = {}
                try:
                    args = json.loads(call.function.arguments or "{}")
                    result = dispatcher.dispatch(name, args, on_delegate=on_delegate)
                    error = _failure_in(result)
                except Exception as exc:  # noqa: BLE001 - surfaced to the orchestrator model, not swallowed
                    error = str(exc) or type(exc).__name__
                    result = None
                if name not in _UNLOGGED_TOOLS:
                    stats.log.record(
                        name,
                        _log_target(name, args if isinstance(args, dict) else {}),
                        task_summary.outcome_of(result, error),
                        error or result or "",
                        model=getattr(dispatcher, "_last_delegate_model", None) if name.startswith("delegate_") or name == "generate_image" else None,
                    )
                if error is None:
                    if name in EXPLORE_TOOLS:
                        target = args.get("pattern") if name == "search" else (args.get("path") or "(whole project)")
                        explore_key = f"{name}:{target}"
                        explore_counts[explore_key] = explore_counts.get(explore_key, 0) + 1
                        if explore_counts[explore_key] >= EXPLORE_REPEAT_THRESHOLD:
                            result += (
                                f"\n\n[Note: {name} on {target!r} has now been called "
                                f"{explore_counts[explore_key]} times this task with no file change in between. "
                                "If you already have what you need, act on it now (edit_file or a delegate_*_task) "
                                "instead of checking it again; if something specific is still unclear, say what's "
                                "missing rather than re-reading or re-searching the same thing.]"
                            )
                    else:
                        explore_counts.clear()  # a real step happened -- exploration gets a fresh slate
                    done_calls[key] = result  # only successes are cached; failures may be retried
                    progress += name != "update_todos"
                else:
                    failures[key] = failures.get(key, 0) + 1
                    last_error[key] = error[:300]
                    if result is None or not result.strip():
                        result = f"{name} failed: {error}"
                    if name == "run_command" and conversation.check_command and _CHECK_COMMAND.search(str(args.get("command", ""))):
                        from wednesday import checks

                        if checks.failure_kind(result) == "cant_run" and conversation.check_command not in str(args.get("command", "")):
                            result += (f"\n\n[That runner isn't available here. This project's tests run with: "
                                       f"{conversation.check_command} -- use exactly that.]")
                    left = MAX_ATTEMPTS_PER_CALL - failures[key]
                    result += (
                        f"\n\n[This step failed (attempt {failures[key]} of {MAX_ATTEMPTS_PER_CALL}). "
                        "Work out why from the error. You can retry it"
                        + (f" ({left} attempt{'s' if left != 1 else ''} left)" if left else " no more times")
                        + ", or unblock it another way: simpler or smaller instructions, a different tool, "
                        "or checking files/the environment first.]"
                    )
            messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
            conversation.tool_indices.append(len(messages) - 1)
            try:
                call_args = json.loads(call.function.arguments or "{}")
            except (TypeError, ValueError):
                call_args = {}
            task.note(name, call_args if isinstance(call_args, dict) else {}, result, round_number)

        _collapse_old_tool_results(messages, conversation.tool_indices, _collapse_batch(frontier_model, cli_provider))

        # Several rounds in a row where nothing worked: stop retrying variations and diagnose.
        if sum(failures.values()) > failed_before and len(done_calls) == done_before:
            fail_streak += 1
        else:
            fail_streak = 0
        if fail_streak >= RECOVERY_AFTER_FAILED_ROUNDS and recoveries < MAX_RECOVERIES:
            recoveries += 1
            fail_streak = 0
            messages.append({"role": "user", "content": RECOVERY_PREFIX + RECOVERY_TEXT.format(n=recoveries, of=MAX_RECOVERIES)})
            conversation.tool_indices.append(len(messages) - 1)

        if gate and gate_hits >= PLAN_GATE_MAX_HITS:
            # The model keeps reaching for build tools; present what it has.
            stats.plan_pending = True
            plan = _plan_from(task, messages)
            messages.append({"role": "assistant", "content": plan})
            _finish()
            return RunResult(answer=plan, stats=stats)

        if round_number % CHECKPOINT_EVERY == 0 and round_number < MAX_ROUNDS:
            if not progress:
                return _stop(
                    messages,
                    stats,
                    _finish,
                    f"Stopped after {round_number} steps: the last {CHECKPOINT_EVERY} only repeated or failed "
                    "earlier steps, so it looked stuck.",
                )
            progress = 0
            if hooks.on_tool is not None:
                hooks.on_tool("checkpoint", f"{round_number} steps so far and still making progress; continuing")
            messages.append(
                {
                    "role": "user",
                    "content": CHECKPOINT_PREFIX + f"You've taken {round_number} steps on this task. If you're making "
                    "progress, carry on with the next step -- no need to stop and ask. If you're stuck or going in "
                    "circles, stop now and give your final answer: what's done, what's blocking, what you tried.",
                }
            )

    return _stop(messages, stats, _finish, f"Stopped after {MAX_ROUNDS} steps without finishing.")


def _plan_from(progress: _Progress, messages: list[dict]) -> str:
    """A plan to show when the orchestrator never wrote one itself: its own
    todo list if it made one, else the last thing it said."""
    todos = [t.get("content", "") for t in progress.todos or [] if t.get("content")]
    if todos:
        steps = "\n".join(f"{i}. {t}" for i, t in enumerate(todos, 1))
        return f"{PLAN_HEADING}\n\n**Steps:**\n{steps}"
    # The calls it reached for are the plan (reported: a plan that was raw {"name": ...} tool-call
    # JSON, which also meant no numbered steps, so the step-by-step build never started).
    refused = _refused_steps(messages)
    if refused:
        steps = "\n".join(f"{i}. {t}" for i, t in enumerate(refused, 1))
        return f"{PLAN_HEADING}\n\n**Steps:**\n{steps}"
    for m in reversed(messages):
        content = (m.get("content") or "").strip() if isinstance(m.get("content"), str) else ""
        if m.get("role") == "assistant" and content and not content.startswith('{"tool_calls"'):
            return f"{PLAN_HEADING}\n\n{content}"
    return f"{PLAN_HEADING}\n\nI haven't worked out the steps yet. Tell me what to change, or ask me to try again."


def _refused_steps(messages: list[dict]) -> list[str]:
    """One plan step per build call the plan gate refused this turn, in order, from the calls
    themselves (API tool_calls or the CLI/local JSON form)."""
    steps: list[str] = []
    for m in messages:
        if m.get("role") != "assistant":
            continue
        calls = []
        for c in m.get("tool_calls") or []:
            fn = (c.get("function") if isinstance(c, dict) else getattr(c, "function", None)) or {}
            name = fn.get("name") if isinstance(fn, dict) else getattr(fn, "name", "")
            raw = fn.get("arguments") if isinstance(fn, dict) else getattr(fn, "arguments", "{}")
            calls.append((name, raw))
        content = m.get("content")
        if isinstance(content, str) and content.startswith('{"tool_calls"'):
            try:
                calls += [(c.get("name"), c.get("arguments") or {}) for c in json.loads(content)["tool_calls"]]
            except (ValueError, KeyError, TypeError):
                pass
        for name, raw in calls:
            if name not in GATED_TOOLS:
                continue
            try:
                args = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
            except ValueError:
                args = {}
            what = " ".join(str(args.get("instructions") or args.get("command") or "").split())
            what = re.split(r"(?<=[.!?])\s|:\s*\\?n|\\n", what)[0][:140].rstrip(" .:")
            target = args.get("path") or ""
            step = (f"{what} ({target})" if target and target not in what else what) or f"{name} {target}".strip()
            if step and step not in steps:
                steps.append(step)
    return steps[:12]


# Bookkeeping, not work the user would want listed in the summary.
_UNLOGGED_TOOLS = {"update_todos", "remember", "forget"}


def _log_target(name: str, args: dict) -> str:
    """A short label of what a step was about, for the task summary."""
    if name.startswith("delegate_") or name == "generate_image":
        return str(args.get("path") or "")
    return _summarize(name, args)[:200]


def _open_items_and_unchecked(progress: _Progress | None) -> tuple[list[str], list[str]]:
    """(plan items not done, files changed since the last check) -- the same
    two things the completion check looks for, computed for a task that
    stopped before it could finish rather than by giving a final answer."""
    if progress is None:
        return [], []
    open_items = [t.get("content", "") for t in progress.todos or [] if t.get("status") != "completed"]
    unchecked = sorted(p for p in progress.changed if p) if progress.changed_at > progress.checked_at else []
    return open_items, unchecked


def _stop(messages, stats, finish, why: str):
    finish()
    # Leave the conversation ready to pick up from: the history ends with
    # this note instead of bare tool results, so "continue" carries on.
    messages.append(
        {
            "role": "assistant",
            "content": f"({why} The work above is kept; if the user says to continue, carry on from the last step.)",
        }
    )
    raise OrchestrationError(f'{why} Nothing was lost: type "continue" to carry on from where it stopped.', stats)
