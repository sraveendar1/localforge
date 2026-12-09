"""Shorten long command output before the orchestrator reads it.

A test run or a build can print thousands of lines, and every line the orchestrator reads is
re-sent on every later step (a paid model pays for it each time). Most of it is noise: the
lines that matter are the failures, the errors and the summary at the end. `condense()`
keeps those (with a little context), and the full output is saved to the session's
scratchpad so the orchestrator can still `read_file` it when the short version isn't enough.
Deterministic on purpose: no model call, so it's instant, free and can't invent anything.
"""

from __future__ import annotations

import re

CONDENSE_AT = 4000  # shorter output is passed through untouched
KEEP_CHARS = 3500  # roughly what the condensed version is allowed to take
TAIL_LINES = 15  # the summary a runner prints at the end
HEAD_LINES = 3  # what ran (runner banner, first line of output)
CONTEXT_BEFORE = 2  # a failure line's file/line usually sits just above it
CONTEXT_AFTER = 3

# Lines worth keeping wherever they are. Covers pytest, unittest, jest/vitest, mocha, cargo,
# go test, tsc/eslint, compilers and plain tracebacks; anything else still keeps its tail.
_IMPORTANT = re.compile(
    r"^(FAILED|ERROR|FAIL\b|E\s{2,}|---\s*FAIL|panicked|thread '.*' panicked)"
    r"|\b(Error|Exception|Traceback|AssertionError|assert(ion)? failed|error(\[\w+\])?:|failed|failures?:"
    r"|No module named|command not found|not recognized as|Cannot find module|SyntaxError|TypeError"
    r"|ReferenceError|undefined reference|segmentation fault)\b"
    r"|[✕✗×●]\s",
    re.IGNORECASE,
)
_NOISE = re.compile(r"^\s*(\.+|[.sxEF]+\s*\[\s*\d+%\])\s*$")  # pytest's progress dots


def condense(output: str) -> tuple[str, bool]:
    """(text to show, whether anything was left out)."""
    if len(output) <= CONDENSE_AT:
        return output, False
    lines = output.splitlines()
    keep: set[int] = set(range(min(HEAD_LINES, len(lines))))
    keep.update(range(max(0, len(lines) - TAIL_LINES), len(lines)))
    for i, line in enumerate(lines):
        if _IMPORTANT.search(line) and not _NOISE.match(line):
            keep.update(range(max(0, i - CONTEXT_BEFORE), min(len(lines), i + CONTEXT_AFTER + 1)))
    tail_start = max(0, len(lines) - TAIL_LINES)
    out: list[str] = []
    used = 0
    last = -1
    # The head and the tail always fit; the failures in between share what's left, in order.
    budget = KEEP_CHARS - sum(len(lines[i]) + 1 for i in keep if i < HEAD_LINES or i >= tail_start)
    for i in sorted(keep):
        middle = HEAD_LINES <= i < tail_start
        if middle and used + len(lines[i]) + 1 > budget:
            continue
        if last >= 0 and i > last + 1:
            out.append(f"[... {i - last - 1} lines ...]")
        line = lines[i] if len(lines[i]) <= 400 else lines[i][:400] + " [...]"
        out.append(line)
        if middle:
            used += len(line) + 1
        last = i
    return "\n".join(out), True
