"""Plain questions go to the local General model; it hands anything bigger to the planner."""

from unittest.mock import patch

import pytest

import localforge.orchestrator as orch

pytestmark = pytest.mark.general_answers
from localforge import general_answer
from localforge.backends import BACKENDS
from localforge.catalog import ModelEntry
from localforge.hardware import HardwareProfile

GENERAL = ModelEntry(name="gemma3:12b", modality="general", runtime="ollama", min_vram_gb=0, min_ram_gb=0, disk_gb=8, quality_tier=2)


@pytest.mark.parametrize("text,expected", [
    ("What does this project do?", True), ("which test command do we use", True), ("how is memory stored?", True),
    ("Can you add a login page?", False), ("fix the failing test", False), ("why did the push fail? fix it", False),
    ("build a todo app", False), ("/usage", False),
])
def test_only_plain_questions_are_tried(text, expected):
    assert general_answer.is_plain_question(text) is expected


def _run(task, reply, installed={"gemma3:12b"}):
    conv = orch.Conversation(brief="## What this project is\nA weather CLI written in Python.")
    sent = {}

    def generate(name, prompt, **kw):
        sent.update(name=name, prompt=prompt)
        return {"type": "text", "content": reply, "tokens": 42}

    planner = []
    with (
        patch.object(BACKENDS["ollama"], "generate", generate),
        patch.object(orch, "_installed_models", return_value=set(installed)),
        patch("localforge.tools.Dispatcher.resolve", lambda self, m: GENERAL),
        patch.object(orch, "build_tool_schemas", return_value=[]),
        patch.object(orch, "_loop", lambda *a, **k: planner.append(1) or orch.RunResult(answer="from the planner", stats=a[-2])),
    ):
        hw = HardwareProfile(os="Linux", arch="x86_64", cpu_cores=8, ram_gb=32, free_disk_gb=100, gpus=[])
        result = orch.run(task, "gpt-5", hardware=hw, conversation=conv)
    return result, sent, planner


def test_a_question_is_answered_by_the_general_model_from_what_is_known():
    result, sent, planner = _run("What does this project do?", "It's a weather CLI written in Python.")
    assert not planner and result.answer.startswith("It's a weather CLI") and "gemma3:12b" in result.answer
    assert "A weather CLI written in Python." in sent["prompt"] and result.stats.local_tokens_generated == 42
    assert result.stats.frontier_prompt_tokens == 0  # the paid model wasn't called


def test_the_general_model_can_hand_the_question_to_the_planner():
    result, _, planner = _run("Why does the test in test_api.py fail?", general_answer.DECLINE)
    assert planner and result.answer == "from the planner"


def test_a_request_for_a_change_or_no_installed_model_goes_straight_to_the_planner():
    assert _run("Can you add caching?", "x")[2]
    assert _run("What does it do?", "x", installed=set())[2]
