"""Questions are answered by the local General model, not the planner.

Asked for: "if the user asks a question, if it is answerable, the general model should pick up the
task and try to answer it." A question about the project ("what does this project do?", "which test
command do we use?", "what did we change last time?") doesn't need the planner, its tools or a paid
model: the General model answers it from what Wednesday already has in hand -- the project brief,
remembered facts, the last session's summary, the file list and the recent conversation.

Only a question that reads as one (ends in "?" or starts with a question word) and asks for no
change is tried, and the General model can decline (`NEEDS_PLANNER`) when the answer needs files
read, something run or anything changed -- then the planner takes it as before, so nothing gets
worse. It never downloads a model (the General model must be installed) and can be switched off
with WEDNESDAY_GENERAL_ANSWERS=off.
"""

from __future__ import annotations

import os
import re

ENV = "WEDNESDAY_GENERAL_ANSWERS"
DECLINE = "NEEDS_PLANNER"
MAX_CONTEXT_CHARS = 9000

_QUESTION_START = re.compile(
    r"^(what|whats|what's|which|who|whom|whose|why|how|when|where|is|are|was|were|does|do|did|can|could|"
    r"should|would|will|explain|tell me|describe|summari[sz]e)\b",
    re.I,
)
# A request to change something is the planner's, however it's phrased ("can you add a login page?").
_CHANGE = re.compile(
    r"\b(add|create|make|build|write|fix|change|update|edit|refactor|rename|delete|remove|implement|install|"
    r"run|deploy|push|commit|pull|merge|generate|set ?up|configure|migrate|upgrade|convert|move|replace|test it)\b",
    re.I,
)


def enabled() -> bool:
    return os.environ.get(ENV, "on").strip().lower() not in ("off", "0", "false", "no")


def is_plain_question(text: str) -> bool:
    t = " ".join((text or "").split())
    if not t or len(t) > 600 or t.startswith("/") or not (t.endswith("?") or _QUESTION_START.match(t)):
        return False
    return not _CHANGE.search(t)


def _recent(messages: list[dict], limit: int = 6) -> str:
    from wednesday import content_blocks

    lines = []
    for m in messages[1:][-limit:]:
        if m.get("role") not in ("user", "assistant"):
            continue
        text = content_blocks.text_of(m.get("content"))
        if text:
            lines.append(f"{m['role']}: {text[:600]}")
    return "\n".join(lines)


def answer(question: str, conversation, dispatcher, force: bool = False) -> tuple[str, str, int] | None:
    """(answer, model, tokens) or None when it should go to the planner. `force` (/btw) asks whatever the
    wording, even with automatic answers switched off."""
    from wednesday.backends import BACKENDS
    from wednesday.tools import NoFittingModelError

    if not force and (not enabled() or not is_plain_question(question)):
        return None
    if getattr(dispatcher, "installed", None) is None:
        return None
    try:
        entry = dispatcher.resolve("general")
    except NoFittingModelError:
        return None
    except Exception:  # noqa: BLE001 - never block the planner over this
        return None
    if entry.name not in dispatcher.installed or entry.runtime != "ollama":
        return None
    parts = []
    if conversation.brief:
        parts.append(f"Project brief:\n{conversation.brief[:3500]}")
    if conversation.facts:
        parts.append(f"Remembered about this project:\n{conversation.facts[:1500]}")
    if conversation.memory:
        parts.append(f"Last session's summary:\n{conversation.memory[:1500]}")
    if conversation.project_snapshot:
        parts.append(f"Files in the project:\n{conversation.project_snapshot[:1500]}")
    if recent := _recent(conversation.messages):
        parts.append(f"Recent conversation:\n{recent}")
    context = "\n\n".join(parts)[:MAX_CONTEXT_CHARS] or "(nothing is known about this project yet)"
    voice = (
        "The question was SPOKEN through Wednesday's listen mode: you hear the user (their speech is transcribed) "
        "and the first line of your answer is read aloud, so never say you can't hear or speak. Start with one "
        "short line of at most 8 words.\n" if getattr(conversation, "voice", False) else "")
    about = "" if getattr(conversation, "mode", "project") == "general" else " about their software project"
    prompt = (
        f"You answer the user's question{about}, plainly, in a few short paragraphs at most, "
        "using ONLY the information below. Don't invent file contents, commands or facts.\n" + voice +
        f"If the information below isn't enough to answer correctly (the answer needs a file read, a command run, "
        f"the internet, or a change made), reply with exactly {DECLINE} and nothing else.\n\n"
        f"{context}\n\nQuestion: {question.strip()}\n\nAnswer:"
    )
    try:
        result = BACKENDS[entry.runtime].generate(entry.name, prompt, context_limit=dispatcher.context_limit(entry))
    except Exception:  # noqa: BLE001 - the planner takes it instead
        return None
    text = str(result.get("content") or "").strip()
    if not text or DECLINE in text[:40].upper().replace(" ", "_") or DECLINE in text:
        return None
    return text, entry.name, int(result.get("tokens") or 0)
