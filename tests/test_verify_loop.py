"""Done means checked (asked for: "loop engineering to ensure that the tasks are completed", and "if it
fails, a clear indication of what the failure was, so the model can resume or get user input").
Reported with a screenshot: the planner ran `python -m pytest` (exit 127) and `python3 -m pytest`
(no pytest), then said "I recommend manually verifying"; the project runs its tests with `uv run pytest`."""

import io
import json

import pytest

from localforge import checks, orchestrator as orch, serve, trust
from localforge.orchestrator import Conversation, RunResult, RunStats


def test_the_test_command_is_found_in_the_project_or_one_folder_down(tmp_path):
    sub = tmp_path / "localforge"
    (sub / "tests").mkdir(parents=True)
    (sub / "pyproject.toml").write_text("[project]\nname='x'\n")
    (sub / "uv.lock").write_text("")
    assert checks.detect(tmp_path) == "cd localforge && uv run pytest -q"
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test": "vitest run"}}))
    (tmp_path / "pnpm-lock.yaml").write_text("")
    assert checks.detect(tmp_path) == "pnpm test"


def test_nothing_is_guessed_for_a_project_without_tests(tmp_path):
    (tmp_path / "pyproject.toml").write_text("")
    assert checks.detect(tmp_path) is None
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test": 'echo "Error: no test specified" && exit 1'}}))
    assert checks.detect(tmp_path) is None


@pytest.mark.parametrize("output, kind", [
    ("exit code 0\n3 passed", "passed"),
    ("exit code 1\nFAILED test_x.py::test_a - assert 1 == 2", "failed"),
    ("exit code 127\nbash: python: command not found", "cant_run"),
    ("exit code 1\n/usr/bin/python3: No module named pytest", "cant_run"),
    ("The user declined to run: uv run pytest", "declined"),
])
def test_a_check_that_failed_is_told_apart_from_one_that_could_not_run(output, kind):
    assert checks.failure_kind(output) == kind


def test_the_plan_is_built_from_the_calls_the_gate_refused_never_shown_as_raw_json():
    call = {"tool_calls": [{"name": "delegate_coding_task", "arguments": {"instructions": "Create a Notion connector. It should: 1. inherit", "path": "app/connectors.py"}},
                           {"name": "delegate_docs_task", "arguments": {"instructions": "Document the connectors.", "path": "README.md"}}]}
    messages = [{"role": "system", "content": "x"}, {"role": "assistant", "content": json.dumps(call)}]
    plan = orch._plan_from(orch._Progress(), messages)
    assert plan.startswith(orch.PLAN_HEADING) and '{"' not in plan
    assert "1. Create a Notion connector (app/connectors.py)" in plan and "2. Document the connectors (README.md)" in plan


def test_a_test_runner_that_is_missing_gets_the_projects_own_command(tmp_path):
    conv = Conversation(check_command="cd app && uv run pytest -q")
    progress = orch._Progress()
    progress.changed, progress.changed_at = {"app/x.py"}, 1
    gaps = orch._completion_gaps(progress, "Done.", "", conv.check_command)
    assert "cd app && uv run pytest -q" in gaps


# --- the loop in the app ---------------------------------------------------------------------------

def _server(tmp_path, run_fn):
    root = tmp_path / "p"
    root.mkdir()
    trust.trust(root)
    (tmp_path / "s").mkdir()
    out = io.StringIO()
    server = serve.StdioServer(root, "ollama/qwen3-coder:30b", None, out=out, run_fn=run_fn, auto_approve=True,
                               scratch_root=tmp_path / "s", conversation=Conversation())
    return server, out, root


def _events(out, kind):
    return [e for e in (json.loads(l) for l in out.getvalue().splitlines() if l.strip()) if e["type"] == kind]


def _stats_with_a_change():
    stats = RunStats()
    stats.log.record("delegate_coding_task", "app.py", "ok", "Updated app.py (+3 -0)")
    return stats


def test_failing_checks_are_fixed_and_checked_again_until_they_pass(tmp_path, monkeypatch):
    fixes = []

    def run_fn(text, model, **kw):
        fixes.append(text)
        (kw["workspace"].root / "ok.txt").write_text("fixed")
        return RunResult(answer="Fixed the bug.", stats=RunStats())

    server, out, root = _server(tmp_path, run_fn)
    monkeypatch.setattr(checks, "detect", lambda r: "test -f ok.txt || (echo 'FAILED test_app.py::test_ok' && exit 1)")
    from localforge.workspace import Workspace
    ws = Workspace(root, approver=server.approve, scratch=tmp_path / "s")
    answer = server._verify_and_fix("Built it.", _stats_with_a_change(), ws)
    assert len(fixes) == 1 and "FAILED test_app.py::test_ok" in fixes[0]  # the failure reached the fix run
    assert "✓ Checked" in answer and "after 1 fix round" in answer
    assert not _events(out, "attention")


def test_checks_that_keep_failing_stop_with_the_failure_shown_and_continue_resumes(tmp_path, monkeypatch):
    server, out, root = _server(tmp_path, lambda *a, **k: RunResult(answer="Tried.", stats=RunStats()))
    monkeypatch.setattr(checks, "detect", lambda r: "echo 'FAILED test_app.py::test_ok - assert 1 == 2' && exit 1")
    from localforge.workspace import Workspace
    ws = Workspace(root, approver=server.approve, scratch=tmp_path / "s")
    answer = server._verify_and_fix("Built it.", _stats_with_a_change(), ws)
    assert "still fails after 3 fix rounds" in answer
    card = _events(out, "attention")[-1]
    assert card["kind"] == "checks_failed" and "assert 1 == 2" in card["output"]
    assert card["actions"] == [{"label": "Keep fixing", "message": "continue"}]
    assert server._verify_resume
    server.handle({"type": "user_message", "text": "continue"})
    server._worker.join(30)
    assert len(_events(out, "attention")) == 2  # the loop ran again (and still fails, so says so again)


def test_checks_that_cannot_run_are_never_called_done(tmp_path, monkeypatch):
    calls = []
    server, out, root = _server(tmp_path, lambda *a, **k: calls.append(1))
    monkeypatch.setattr(checks, "detect", lambda r: "definitely-not-a-real-tool-xyz test")
    from localforge.workspace import Workspace
    ws = Workspace(root, approver=server.approve, scratch=tmp_path / "s")
    answer = server._verify_and_fix("Built it.", _stats_with_a_change(), ws)
    assert "Not verified" in answer and not calls  # no "fix" for a missing tool
    assert _events(out, "attention")[-1]["kind"] == "checks_cant_run"


def test_a_step_that_fails_shows_what_failed_and_how_to_carry_on(tmp_path):
    def run_fn(text, model, **kw):
        if "Do step 1" in text:
            raise RuntimeError("the writer crashed: out of memory")
        stats = RunStats()
        stats.plan_pending = True
        return RunResult(answer="## Proposed plan\n**Steps:**\n1. Create a.py\n2. Create b.py", stats=stats)

    server, out, root = _server(tmp_path, run_fn)
    server.handle({"type": "user_message", "text": "build two modules a and b for the project please"})
    for _ in range(3):
        if server._worker:
            server._worker.join(30)
    card = _events(out, "attention")[-1]
    assert card["kind"] == "step_failed" and "out of memory" in card["output"]
    assert {"label": "Continue at step 1", "message": "continue"} in card["actions"]
