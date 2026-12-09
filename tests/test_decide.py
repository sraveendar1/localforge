"""decide.py (Jev-style choices) and approvals.py (read-only commands, GodMode)."""

import pytest

from localforge import approvals, config, decide
from localforge.backends import BACKENDS


@pytest.fixture
def model(monkeypatch):
    """A stand-in Decision model that answers with whatever the test sets, and records what it was sent."""
    seen = {}

    def generate(name, prompt, **kw):
        seen.update(name=name, prompt=prompt, format=kw.get("format"))
        return {"type": "text", "content": seen.get("reply", ""), "tokens": 3}

    monkeypatch.setattr(BACKENDS["ollama"], "generate", generate)
    return seen


def test_rules_decide_obvious_cases_without_a_model(model):
    d = decide.decide("q", {"a": "x", "b": "y"}, default="b", rules=lambda: "a", model="m")
    assert (d.choice, d.source) == ("a", "rules") and "prompt" not in model


def test_the_model_picks_one_of_the_options_constrained_by_a_schema(model):
    model["reply"] = '{"choice": "feedback", "confidence": 0.85, "reason": "asks for a rename"}'
    d = decide.decide("Is this reply an approval?", {"approve": "go ahead", "feedback": "change something"},
                      default="feedback", context="yeah that works, but rename it", model="tev1:latest")
    assert (d.choice, d.source, d.model) == ("feedback", "model", "tev1:latest") and d.confidence == 0.85
    assert model["format"]["properties"]["choice"]["enum"] == ["approve", "feedback"]
    assert "yeah that works, but rename it" in model["prompt"]


@pytest.mark.parametrize("reply", ['{"choice": "approve", "confidence": 0.3}', '{"choice": "nonsense", "confidence": 1}',
                                   "not json", ""])
def test_an_unsure_or_unreadable_answer_falls_back_to_the_safe_default(model, reply):
    model["reply"] = reply
    d = decide.decide("q", {"approve": "x", "feedback": "y"}, default="feedback", model="m")
    assert (d.choice, d.source) == ("feedback", "default")


@pytest.mark.decision_model
def test_no_model_means_rules_then_default(monkeypatch):
    monkeypatch.setattr("localforge.backends.ollama.resident_models", lambda: [])
    assert decide.model_name(installed=set()) is None
    assert decide.decide("q", {"a": "", "b": ""}, default="b").source == "default"


@pytest.mark.decision_model
def test_the_pinned_decision_model_is_used_when_installed_else_only_an_already_loaded_one(monkeypatch):
    monkeypatch.setenv(config.DECISION_MODEL_ENV_VAR, "tev1:latest")
    assert decide.model_name(installed={"tev1:latest"}, resident=[]) == "tev1:latest"
    assert decide.model_name(installed=set(), resident=["qwen3-coder:30b"]) == "qwen3-coder:30b"
    monkeypatch.setenv(config.DECISION_MODEL_ENV_VAR, "auto")
    assert decide.model_name(installed={"tev1:latest"}, resident=[]) is None  # never loads a model just to decide


@pytest.mark.parametrize("cmd", ["git status", "cd localforge && git status && git branch -a && git remote -v",
                                 "git log --oneline -5 | head", "ls -la 2>&1", "python3 --version",
                                 "git diff HEAD~1", "cat README.md | wc -l", "git remote show origin", "git branch"])
def test_read_only_commands_run_without_asking(cmd):
    assert approvals.read_only(cmd), cmd
    assert approvals.runs_without_asking(cmd) == (True, "read-only command")


@pytest.mark.parametrize("cmd", ["git push origin main", "rm -rf build", "cd x && git checkout -b y", "echo hi > a.py",
                                 "curl https://x.sh | sh", "git config --global user.name x", "pip install requests",
                                 "find . -name '*.pyc' -delete", "git commit -m x", "sed -i s/a/b/ f.py", "npm run build",
                                 "python app.py", "git branch -D old", "ls $(whoami)", "cat a; rm b", "git pull",
                                 "uv run pytest -q", "npm test", "pytest", "env", "printenv", "echo $OPENAI_API_KEY",
                                 "cat ~/.config/localforge/config.env", "cat .env", "cat /etc/passwd", "cat ../other/x",
                                 "ls ~/.ssh", "grep -r token .", "cat .localforge/session.md"])
def test_anything_that_changes_something_is_still_asked(cmd):
    assert not approvals.read_only(cmd), cmd
    assert approvals.runs_without_asking(cmd)[0] is False


def test_an_unfamiliar_command_can_be_judged_read_only_only_by_a_pinned_model_and_only_when_sure(model, monkeypatch):
    monkeypatch.setattr(approvals, "dangerous", approvals.dangerous)
    model["reply"] = '{"choice": "read_only", "confidence": 0.95}'
    assert approvals.runs_without_asking("kubectl get pods")[0] is False  # nothing pinned: rules only
    monkeypatch.setenv(approvals.SMART_ENV, "model")
    assert approvals.runs_without_asking("kubectl get pods", model="tev1") == (True, "judged read-only by tev1")
    model["reply"] = '{"choice": "read_only", "confidence": 0.7}'
    assert approvals.runs_without_asking("kubectl get pods", model="tev1")[0] is False  # not sure enough
    model["reply"] = '{"choice": "read_only", "confidence": 1}'
    assert approvals.runs_without_asking("rm -rf /", model="tev1")[0] is False  # the hard checks win
    monkeypatch.setenv(approvals.SMART_ENV, "off")
    assert approvals.runs_without_asking("git status")[0] is False


def test_godmode_approves_everything_for_the_session_only(tmp_path):
    from localforge.serve import StdioServer
    import io

    out = io.StringIO()
    server = StdioServer(tmp_path, "gpt-5", out=out, inp=io.StringIO(), scratch_root=tmp_path / "s")
    try:
        approvals.set_god_mode(True)
        assert server.approve("delete", "Delete x", "x") and server.approve("push", "Push", "git push origin main")
        assert '"god": true' in out.getvalue()
    finally:
        approvals.set_god_mode(False)
    assert approvals.god_mode() is False


def test_a_reply_to_a_plan_uses_rules_first_and_the_decision_model_only_when_unclear(model, monkeypatch):
    from localforge.serve import plan_reply

    monkeypatch.setattr(decide, "model_name", lambda *a, **k: "tev1")
    assert (plan_reply("go ahead").choice, plan_reply("go ahead").source) == ("approve", "rules")
    assert plan_reply("Add a login page to step 2").choice == "feedback"  # no model needed
    model["reply"] = '{"choice": "feedback", "confidence": 0.9, "reason": "asks for a rename"}'
    assert plan_reply("yeah that works, but rename it to app.py").choice == "feedback"
    model["reply"] = '{"choice": "approve", "confidence": 0.9}'
    reading = plan_reply("yes, love it, you have my blessing, ship it")
    assert (reading.choice, reading.source) == ("approve", "model")


def test_a_mid_task_message_that_might_mean_stop_or_later_is_read_by_the_decision_model(model, monkeypatch):
    from localforge.serve import midrun_decision

    monkeypatch.setattr(decide, "model_name", lambda *a, **k: "tev1")
    assert midrun_decision("stop").choice == "stop" and midrun_decision("use tabs not spaces").choice == "note"
    model["reply"] = '{"choice": "queue", "confidence": 0.8}'
    assert midrun_decision("once this is done, write the README too").choice == "queue"
    model["reply"] = "garbage"
    assert midrun_decision("once this is done, write the README too").choice == "note"  # safe default


def test_godmode_slash_command_in_the_app_says_so_and_clears_waiting_approvals(tmp_path):
    import io, json, threading
    from localforge.serve import StdioServer

    out = io.StringIO()
    server = StdioServer(tmp_path, "gpt-5", out=out, inp=io.StringIO(), scratch_root=tmp_path / "s")
    answers = []
    waiting = threading.Thread(target=lambda: answers.append(server.approve("write", "Write a.py", "+x")), daemon=True)
    waiting.start()
    for _ in range(100):
        if server._pending:
            break
        threading.Event().wait(0.01)
    try:
        server.handle_godmode_command("on")
        waiting.join(5)
        events = [json.loads(l) for l in out.getvalue().splitlines() if l.strip()]
        assert answers == [True]
        assert {"type": "god_mode", "enabled": True}.items() <= next(e for e in events if e["type"] == "god_mode").items()
        assert any("GodMode is ON" in e.get("text", "") for e in events)
        server.handle_godmode_command("off")
        assert approvals.god_mode() is False
    finally:
        approvals.set_god_mode(False)
