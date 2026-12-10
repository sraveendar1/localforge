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


def _server(tmp_path):
    import io
    from localforge.serve import StdioServer

    out = io.StringIO()
    return StdioServer(tmp_path, "gpt-5", out=out, inp=io.StringIO(), scratch_root=tmp_path / "s"), out


def _texts(out):
    import json
    return [json.loads(l).get("text", "") for l in out.getvalue().splitlines() if l.strip() and '"system_text"' in l]


def test_btw_asks_the_general_model_on_the_side(tmp_path, monkeypatch):
    import time
    server, out = _server(tmp_path)
    monkeypatch.setattr(general_answer, "answer", lambda q, conv, disp, force=False: ("It uses pytest.", "gemma3:12b", 5) if force else None)
    monkeypatch.setattr(server, "_local_dispatcher", lambda: object())
    server.handle_btw_command("which test command do we use")
    for _ in range(50):
        if any(t.startswith("btw (gemma3:12b)") for t in _texts(out)):
            break
        time.sleep(0.05)
    assert "btw (gemma3:12b): It uses pytest." in _texts(out)
    assert server.conversation.messages == []  # a side question leaves the conversation alone
    server.handle_btw_command("")
    assert "Type /btw followed by a question" in _texts(out)[-1]


def test_tell_says_what_to_do_instead_of_failing(tmp_path, monkeypatch):
    server, out = _server(tmp_path)
    server.handle_tell_command("")
    assert "You don't need /tell" in _texts(out)[-1]
    server.handle_tell_command("use celsius")
    assert "No task is running" in _texts(out)[-1]
    monkeypatch.setattr(type(server), "busy", property(lambda self: True))
    server.handle_tell_command("use celsius")
    assert server._notes == ["use celsius"] and "Sent to the running task" in _texts(out)[-1]
