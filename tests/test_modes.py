"""General / Project modes (asked for: "switch it up similar to Claude Code and Claude Chat"). General is a
plain assistant: no plan step, no project snapshot or brief, no checks, no goal or AGENTS.md. Project is the
coding harness, unchanged."""

from __future__ import annotations

import io
import json

from wednesday import config, trust
from wednesday.orchestrator import Conversation, RunResult, RunStats
from wednesday.serve import StdioServer


def _server(root, run_fn, mode="project"):
    out = io.StringIO()
    (root / "scratch").mkdir(exist_ok=True)
    if mode == "project":
        trust.trust(root)
    return StdioServer(root, "claude-opus-5", None, out=out, run_fn=run_fn, scratch_root=root / "scratch",
                       conversation=Conversation(), mode=mode), out


def _events(out, kind):
    return [e for e in (json.loads(line) for line in out.getvalue().splitlines() if line.strip()) if e["type"] == kind]


def test_general_mode_has_no_project_focus():
    conv = Conversation(project_snapshot="Project folder: /x", brief="## What this project is\nA shop.", mode="general")
    conv.plan_required = True
    text = conv.system_message()["content"]
    assert text.startswith("You are Wednesday, a friendly assistant the user chats with")
    assert "Project folder: /x" not in text and "A shop." not in text and "Proposed plan" not in text
    conv.mode = "project"
    assert "Project folder: /x" in conv.system_message()["content"]


def test_a_chat_in_the_wednesday_folder_needs_no_trust_and_plans_nothing(tmp_path):
    chat = config.chat_dir(create=True)
    seen = []

    def run_fn(text, model, **kw):
        seen.append((kw.get("plan_gate"), kw["conversation"].mode))
        return RunResult(answer="Paris.", stats=RunStats())

    server, out = _server(chat, run_fn, mode="general")
    assert trust.is_trusted(chat)
    server.handle({"type": "user_message", "text": "What's the capital of France?"})
    server._worker.join(5)
    assert seen == [(None, "general")]  # no plan gate in General mode
    assert not (chat / ".wednesday" / "goal.md").exists()  # a chat records no project goal


def test_switching_modes_in_a_project(tmp_path):
    kinds = []

    def run_fn(text, model, **kw):
        kinds.append((kw.get("plan_gate"), kw["conversation"].mode))
        return RunResult(answer="ok", stats=RunStats())

    server, out = _server(tmp_path, run_fn)
    server.handle({"type": "user_message", "text": "/mode general"})
    assert _events(out, "mode")[-1]["mode"] == "general"
    server.handle({"type": "user_message", "text": "Explain recursion in two sentences please"})
    server._worker.join(5)
    server.handle({"type": "set_mode", "mode": "project"})
    server.handle({"type": "user_message", "text": "Add a README describing the app"})
    server._worker.join(5)
    assert kinds == [(None, "general"), (True, "project")]
    assert _events(out, "settings")[-1]["mode"] == "project"


def test_the_chat_folder_is_never_created_just_by_asking(tmp_path, monkeypatch):
    monkeypatch.setenv("WEDNESDAY_CHAT_DIR", str(tmp_path / "chats"))
    assert not config.chat_dir().exists()
    assert config.chat_dir(create=True).is_dir()


def test_general_mode_is_a_chatbot_with_only_lookup_memory_and_desktop_tools(monkeypatch):
    # asked for: "in general mode I want it to behave like a bot"
    from wednesday import orchestrator

    seen = {}

    def fake_complete(model, messages, tools, **kw):
        seen["tools"] = sorted(orchestrator._tool_name(t) for t in tools)
        seen["system"] = messages[0]["content"]
        raise orchestrator.OrchestrationError("stop here")

    monkeypatch.setattr(orchestrator, "_call_frontier", lambda orch, hooks, messages, tools, *a, **k: fake_complete(None, messages, tools))
    conv = Conversation(mode="general")
    try:
        orchestrator.run("hello", "claude-opus-5", conversation=conv)
    except Exception:
        pass
    assert set(seen["tools"]) <= {"web_search", "fetch_url", "remember", "forget"} | {t for t in seen["tools"] if t.startswith("desktop_")}
    assert "web_search" in seen["tools"] and not any(t.startswith("delegate_") or t in ("run_command", "edit_file") for t in seen["tools"])
    assert "like a chatbot" in seen["system"]


def test_a_spoken_request_is_told_it_can_be_heard_and_to_lead_with_the_result(tmp_path):
    # reported: "are you able to hear me" got "I cannot speak"; asked for: "it should just say playing song"
    convs = []

    def run_fn(text, model, **kw):
        convs.append((kw["conversation"].voice, kw["conversation"].system_message()["content"]))
        return RunResult(answer="Yes, I can hear you.", stats=RunStats())

    server, out = _server(config.chat_dir(create=True), run_fn, mode="general")
    server.handle({"type": "user_message", "text": "Are you able to hear me", "voice": True})
    server._worker.join(5)
    server.handle({"type": "user_message", "text": "What time is it"})
    server._worker.join(5)
    (spoken, system), (typed, _) = convs
    assert spoken and "never say you can't hear" in system and "Playing Watermelon Sugar High." in system
    assert not typed  # a typed message isn't treated as spoken
