"""Decisions with a fixed set of answers, made by the Decision model ("System 1", Jev-style).

LocalForge keeps having to choose one of a few known options: is a message sent mid-task a stop, a
note for the running task, or a new task? Is a reply to a plan an approval or more feedback? Is an
unfamiliar shell command read-only? Free-text generation is the wrong tool for that, and plain word
matching misfires on wording it doesn't expect ("yeah that works, but rename it").

`decide()` asks for exactly one of the given options plus a confidence, as JSON constrained to those
options (Ollama's `format` takes a JSON schema), so the model can't answer anything else. Rules come
first: an obvious case never costs a model call. The model is only asked when the rules can't tell,
and an answer below `min_confidence`, an unreadable reply or no model at all falls back to the
default, so a decision is never worse than the rules alone.

Which model: the Decision model the user chose (if it's installed), otherwise only a local model
that Ollama already has loaded (free: no extra load, nothing evicted). Never a download, never a
paid model. With no model, `decide()` is just the rules.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass
from typing import Callable

from localforge import config

DECIDE_TIMEOUT = 20.0  # seconds; a decision that takes longer than this isn't worth waiting for
MIN_CONFIDENCE = 0.6

PROMPT = """You make one decision for a coding assistant. Pick exactly one option.

Question: {question}

Options:
{options}
{context}
Reply with JSON only: {{"choice": "<one option id>", "confidence": <0.0 to 1.0>, "reason": "<one short sentence>"}}"""


@dataclass
class Decision:
    choice: str
    confidence: float = 1.0
    reason: str = ""
    source: str = "rules"  # "rules" | "model" | "default"
    model: str = ""


def _pinned() -> str:
    value = os.environ.get(config.DECISION_MODEL_ENV_VAR, "").strip()
    return "" if value.lower() in ("", "auto") else value


def model_name(installed: set[str] | None = None, resident: list[str] | None = None) -> str | None:
    """The model decisions are asked of, or None: the pinned Decision model when it's on disk, else a
    local model Ollama already has loaded. `installed`/`resident` are for tests and callers that
    already know; otherwise Ollama is asked (quickly; a failure means no model)."""
    from localforge.backends.ollama import OllamaBackend, resident_models

    pinned = _pinned()
    if pinned:
        if installed is None:
            try:
                installed = set(OllamaBackend().list_installed())
            except Exception:  # noqa: BLE001 - Ollama not reachable: no model
                installed = set()
        if pinned in installed:
            return pinned
    if resident is None:
        resident = resident_models() or []
    return resident[0] if resident else None


def pinned_model_available() -> bool:
    return bool(_pinned()) and model_name(resident=[]) == _pinned()


def _ask(model: str, question: str, options: dict[str, str], context: str) -> Decision | None:
    from localforge.backends import BACKENDS
    from localforge.cli_transport import _extract_json

    listed = "\n".join(f"- {key}: {meaning}" for key, meaning in options.items())
    prompt = PROMPT.format(question=question, options=listed, context=f"\nContext:\n{context.strip()[:2000]}\n" if context else "")
    schema = {
        "type": "object",
        "properties": {
            "choice": {"type": "string", "enum": list(options)},
            "confidence": {"type": "number"},
            "reason": {"type": "string"},
        },
        "required": ["choice", "confidence"],
    }
    box: list = []

    def call() -> None:
        try:
            box.append(BACKENDS["ollama"].generate(model, prompt, context_limit=8192, format=schema))
        except Exception as exc:  # noqa: BLE001 - a decision hiccup falls back to the default
            box.append(exc)

    worker = threading.Thread(target=call, daemon=True)
    worker.start()
    worker.join(DECIDE_TIMEOUT)
    if not box or isinstance(box[0], Exception):
        return None
    data = _extract_json(str(box[0].get("content") or ""))
    if not isinstance(data, dict) or data.get("choice") not in options:
        return None
    try:
        confidence = max(0.0, min(1.0, float(data.get("confidence", 0))))
    except (TypeError, ValueError):
        confidence = 0.0
    return Decision(str(data["choice"]), confidence, str(data.get("reason") or "")[:200], "model", model)


def decide(
    question: str,
    options: dict[str, str],
    default: str,
    rules: Callable[[], str | None] | None = None,
    context: str = "",
    min_confidence: float = MIN_CONFIDENCE,
    model: str | None = None,
    use_model: bool = True,
) -> Decision:
    """One of `options` (id -> what it means). Rules first, then the Decision model, then `default`."""
    if rules is not None:
        choice = rules()
        if choice is not None:
            return Decision(choice, 1.0, "matched a rule", "rules")
    if use_model:
        name = model if model is not None else model_name()
        if name:
            answer = _ask(name, question, options, context)
            if answer is not None and answer.confidence >= min_confidence:
                return answer
    return Decision(default, 0.0, "no confident decision; used the safe default", "default")


def describe(decision: Decision) -> str:
    """For logs and tests."""
    return json.dumps(decision.__dict__)
