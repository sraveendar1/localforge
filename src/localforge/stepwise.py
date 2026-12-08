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


def _summary(answer: str) -> str:
    text = " ".join((answer or "").split())
    return text[:240] + ("…" if len(text) > 240 else "")


def check(step: Step, result) -> str | None:
    """Why a step that *says* it's done isn't, or None. A small model will happily answer "Created
    greet.py" after the write failed; the step's own log is what counts: a problem it didn't recover
    from, or a file the step names that was never written."""
    from localforge import task_summary

    log = getattr(getattr(result, "stats", None), "log", None)
    if log is None:
        return None
    summary = task_summary.build(log, "completed")
    bad = [p for p in summary.get("problems") or [] if not p.get("recovered") and not p.get("advisory")]
    if bad:
        return bad[-1].get("plain") or bad[-1].get("error") or "a step failed"
    written = {f.get("path", "").rsplit("/", 1)[-1] for f in summary.get("files") or []}
    named = {f.rsplit("/", 1)[-1] for f in step.files if not f.startswith(("http", "www."))}
    if named and summary.get("delegations") is not None and not (named & written) and not summary.get("commands"):
        return f"it finished without writing {', '.join(sorted(named))}"
    return None


def run_plan(
    plan: str,
    run_step: Callable[[Step, str, bool], object],
    on_status: Callable[[Step, str, str], None] | None = None,
    is_cancel: Callable[[BaseException], bool] = lambda exc: False,
    start_at: int = 1,
    done: list[StepResult] | None = None,
    max_parallel: int = MAX_PARALLEL,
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
        for tries in (1, 2):
            status(step, "in_progress", "")
            try:
                result = run_step(step, step_task(plan, step, done, total, error), parallel)
            except BaseException as exc:  # noqa: BLE001 - reported per step, retried once
                if is_cancel(exc) or isinstance(exc, KeyboardInterrupt):
                    raise
                error = str(exc) or type(exc).__name__
                continue
            if (why := check(step, result)) is not None:
                error = why
                continue
            summary = _summary(getattr(result, "answer", ""))
            status(step, "completed", summary)
            return StepResult(step, True, summary, attempts=tries)
        status(step, "failed", error)
        return StepResult(step, False, error=error, attempts=2)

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
