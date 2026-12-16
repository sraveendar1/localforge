"""Build an approved plan one step at a time (asked for: "for the open-weighted models it should
always go with the plan mode first; once the user approves the plan, the build phase has to be
broken down into smaller segments... tasks that can be done in parallel can be done as well").

Why: an open-weight planner given the whole build in one long conversation got slower every step
(the prompt grows, and Ollama re-reads it) and lost the thread: it repeated reads, forgot what was
decided, and in one report told the user it had no permission to write. Here each step of the
approved plan runs as its own short task, the way Claude Code hands work to a subagent: a fresh,
small context holding the approved plan, one line for each step already done, and the one step to
do now. Steps the plan marks "[independent]" (and that touch different files) run side by side.

This module is pure orchestration: it knows nothing about the protocol or the UI. The caller passes
`run_step(step, task_text) -> RunResult` and gets back what happened to each step.
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable
from wednesday.config import PRIVATE_DIRS

MAX_PARALLEL = 2  # steps built side by side; they share the machine (and usually one local model)
MIN_STEPS = 2  # a one-step plan is just run as it is
_STEP = re.compile(r"^\s*(?:\d+[.)]|[-*•])\s+(.+?)\s*$")
_INDEPENDENT = re.compile(r"\[\s*independent\s*\]|\(\s*independent\s*\)", re.I)
_FILE = re.compile(r"[\w./-]+\.[A-Za-z0-9]{1,8}\b")


@dataclass
class Step:
    number: int
    title: str
    independent: bool = False
    files: set[str] = field(default_factory=set)


@dataclass
class StepResult:
    step: Step
    ok: bool
    summary: str = ""
    error: str = ""
    attempts: int = 1
    tried: list[str] = field(default_factory=list)  # what each failed attempt hit, oldest first
    needs_user: str = ""  # set when the step can only go on with something the user has to do


def parse(plan: str) -> list[Step]:
    """The numbered steps under the plan's **Steps:** heading (the layout PLAN_FIRST asks for), or,
    when there's no such heading, every numbered line."""
    lines = (plan or "").splitlines()
    has_heading = any(l.strip().lower().startswith("**steps") for l in lines)
    in_steps = not has_heading
    titles: list[str] = []
    for line in lines:
        low = line.strip().lower()
        if low.startswith("**steps"):
            in_steps = True
            continue
        if has_heading and in_steps and low.startswith("**"):
            break  # Checks / Needs your decision
        if in_steps and (m := _STEP.match(line)) and re.match(r"^\s*\d", line):
            titles.append(m.group(1))
    steps = []
    for i, raw in enumerate(titles[:20], 1):
        title = re.sub(r"\*\*|__|`|(?<!\w)\*|\*(?!\w)", "", _INDEPENDENT.sub("", raw)).strip(" -–—")
        steps.append(Step(i, title, bool(_INDEPENDENT.search(raw)), set(_FILE.findall(raw))))
    return steps


def batches(steps: list[Step], max_parallel: int = MAX_PARALLEL) -> list[list[Step]]:
    """In plan order. Consecutive independent steps that name different files go together (up to
    `max_parallel`); every other step runs on its own, after everything before it."""
    out: list[list[Step]] = []
    for step in steps:
        last = out[-1] if out else None
        if (
            step.independent and last and all(s.independent for s in last) and len(last) < max_parallel
            and not any(step.files & s.files for s in last)
        ):
            last.append(step)
        else:
            out.append([step])
    return out


def step_task(plan: str, step: Step, done: list[StepResult], total: int, retry_error: str = "") -> str:
    """What one step's own short task says."""
    finished = "\n".join(f"- Step {r.step.number} ({r.step.title}): {r.summary or 'done'}" for r in done) or "- nothing yet"
    retry = (f"\n\nA first attempt at this step failed: {retry_error[:600]}\nTake a different approach this time "
             "(smaller pieces, clearer instructions, or check the files first).") if retry_error else ""
    return (
        f"The user approved this plan:\n\n{plan.strip()}\n\n"
        f"Already done:\n{finished}\n\n"
        f"Do step {step.number} of {total} now, and only this step: {step.title}\n"
        "Make the changes this step needs (delegate_coding_task / delegate_docs_task with a path writes a file), "
        "check them, then reply with final_answer: one or two sentences saying which files you changed and how you "
        "checked them. Don't start other steps." + retry
    )


MAX_RECOVERIES = 2  # diagnose-and-try-another-way rounds after the two ordinary attempts
NEEDS_USER = "NEEDS_USER:"


def recovery_task(plan: str, step: Step, done: list[StepResult], total: int, tried: list[str], round_no: int) -> str:
    """The task for a step that already failed: find the cause, then reach the same result another way."""
    finished = "\n".join(f"- Step {r.step.number} ({r.step.title}): {r.summary or 'done'}" for r in done) or "- nothing yet"
    history = "\n".join(f"{i}. {t[:400]}" for i, t in enumerate(tried, 1))
    return (
        f"The user approved this plan:\n\n{plan.strip()}\n\n"
        f"Already done:\n{finished}\n\n"
        f"Step {step.number} of {total} ({step.title}) has not worked yet. What went wrong so far:\n{history}\n\n"
        f"This is recovery round {round_no} of {MAX_RECOVERIES}. Do not repeat anything above. First find out WHY it "
        "failed: look at the real situation with read-only tools (list_files, read_file, search, a status or "
        "version command) and name the cause in one sentence. Then reach the same result a different way "
        "(another command or tool, smaller pieces, a different approach to the same goal), do it, and check it. "
        "Do not change git's global settings, credentials, or anything outside this project to work around it. "
        f"If the cause is something only the user can fix (a missing login or token, a tool that isn't installed, a "
        f"permission), start your final answer with {NEEDS_USER} and say exactly what they need to do. "
        "Otherwise finish with final_answer: what was wrong, what you did instead, and how you checked it. "
        "Do only this step."
    )


def _summary(answer: str) -> str:
    text = " ".join((answer or "").split())
    return text[:240] + ("…" if len(text) > 240 else "")


def check(step: Step, result, root=None) -> str | None:
    """Why a step that *says* it's done isn't, or None. A small model will happily answer "Created
    greet.py" after the write failed; the step's own log is what counts: a problem it didn't recover
    from, or a file the step names that was never written."""
    from wednesday import task_summary

    answer = (getattr(result, "answer", "") or "").strip()
    if not answer or re.fullmatch(r'\{\s*"tool_calls"\s*:\s*\[\s*\]\s*\}', answer):
        return "it gave no answer at all (an empty reply), so nothing is known to have happened"
    log = getattr(getattr(result, "stats", None), "log", None)
    if log is None:
        return None
    summary = task_summary.build(log, "completed")
    bad = [p for p in summary.get("problems") or [] if not p.get("recovered") and not p.get("advisory")]
    if bad:
        return bad[-1].get("plain") or bad[-1].get("error") or "a step failed"
    if _is_command_step(step) and not summary.get("commands") and not summary.get("files"):
        return ("it says it's done but never ran anything: a step that names a command has to run it now "
                "(earlier steps' results are not a reason to skip it)")
    written = {f.get("path", "").rsplit("/", 1)[-1] for f in summary.get("files") or []}
    named = {f.rsplit("/", 1)[-1] for f in step.files if not f.startswith(("http", "www."))}
    if named and summary.get("delegations") is not None and not (named & written) and not summary.get("commands"):
        # A step whose file is already there (from earlier work, or a plan worded as "Created x.py") and that
        # found nothing to change is done; retrying it only made it answer the same thing four times
        # (reported with a screenshot of "Step 1 of 5: Created src/market_data.py..." repeated).
        if root is not None and all(_exists(root, f) for f in step.files if not f.startswith(("http", "www."))):
            return None
        return f"it finished without writing {', '.join(sorted(named))}"
    return None


def _exists(root, name: str) -> bool:
    from pathlib import Path

    base = Path(root)
    if (base / name).is_file():
        return True
    leaf = name.rsplit("/", 1)[-1]  # a plan may name src/x.py as x.py, or the other way round
    try:
        return any(p.is_file() for p in base.rglob(leaf) if not PRIVATE_DIRS.intersection(p.parts) and "node_modules" not in p.parts)
    except OSError:
        return False


_COMMAND_STEP = re.compile(r"`[^`]+`|^\s*(cd|git|run|npm|pnpm|yarn|pip|uv|pytest|make|cargo|go|docker)\b", re.IGNORECASE)


def _is_command_step(step: Step) -> bool:
    return bool(_COMMAND_STEP.search(step.title or ""))


def run_plan(
    plan: str,
    run_step: Callable[[Step, str, bool], object],
    on_status: Callable[[Step, str, str], None] | None = None,
    is_cancel: Callable[[BaseException], bool] = lambda exc: False,
    start_at: int = 1,
    done: list[StepResult] | None = None,
    max_parallel: int = MAX_PARALLEL,
    root=None,
) -> tuple[list[StepResult], list[Step]]:
    """Build the plan from step `start_at`. `run_step(step, task_text, in_parallel)` runs one step
    and returns a RunResult (anything with `.answer`); an exception is a failure, retried once with
    the error in the task. A cancellation (`is_cancel`) is re-raised at once. The build stops at the
    first step that still fails, so nothing is built on top of a broken step.

    Returns (results of the steps that ran, the steps not started)."""
    steps = [s for s in parse(plan) if s.number >= start_at]
    total = len(parse(plan))
    done = list(done or [])
    status = on_status or (lambda step, state, text: None)

    def attempt(step: Step, parallel: bool) -> StepResult:
        error = ""
        tried: list[str] = []
        total_rounds = 2 + MAX_RECOVERIES
        for tries in range(1, total_rounds + 1):
            why = f" -- last time: {error[:200]}" if error else ""
            status(step, "in_progress", "" if tries == 1 else (f"trying again ({tries} of {total_rounds}){why}" if tries <= 2 else
                                                              f"diagnosing and trying another way ({tries - 2} of {MAX_RECOVERIES}){why}"))
            task = (step_task(plan, step, done, total, error) if tries <= 2
                    else recovery_task(plan, step, done, total, tried, tries - 2))
            try:
                result = run_step(step, task, parallel)
            except BaseException as exc:  # noqa: BLE001 - reported per step, then retried another way
                if is_cancel(exc) or isinstance(exc, KeyboardInterrupt):
                    raise
                error = str(exc) or type(exc).__name__
                tried.append(error)
                continue
            answer = (getattr(result, "answer", "") or "").strip()
            if tries > 2 and answer.startswith(NEEDS_USER):
                ask = answer[len(NEEDS_USER):].strip()
                status(step, "failed", ask)
                return StepResult(step, False, error=ask, attempts=tries, tried=tried, needs_user=ask)
            if (why := check(step, result, root)) is not None:
                error = why
                tried.append(why)
                continue
            summary = _summary(answer)
            status(step, "completed", summary)
            return StepResult(step, True, summary, attempts=tries, tried=tried)
        status(step, "failed", error)
        return StepResult(step, False, error=error, attempts=total_rounds, tried=tried)

    results: list[StepResult] = []
    groups = batches(steps, max_parallel)
    for i, group in enumerate(groups):
        if len(group) == 1:
            outcome = [attempt(group[0], False)]
        else:
            with ThreadPoolExecutor(max_workers=len(group)) as pool:
                outcome = list(pool.map(lambda s: attempt(s, True), group))
        results += outcome
        done += [r for r in outcome if r.ok]
        if not all(r.ok for r in outcome):
            left = [s for g in groups[i + 1:] for s in g]
            return results, left
    return results, []
