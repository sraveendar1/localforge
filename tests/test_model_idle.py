"""Local models go back to sleep when nothing is running, and a finished task
that did nothing doesn't keep a local model busy afterwards (reported: "once the
task is finished the open-weight models are still running to confirm things...
when the model is no longer used it should go back to sleep")."""

import io
from unittest.mock import MagicMock, patch

from localforge import trust
from localforge.backends import ollama
from localforge.orchestrator import Conversation, RunResult, RunStats
from localforge.serve import StdioServer


def _server(tmp_path, run_fn):
    (tmp_path / "scratch").mkdir(exist_ok=True)
    trust.trust(tmp_path)
    return StdioServer(tmp_path, "ollama/gemma3:27b", None, out=io.StringIO(), run_fn=run_fn, auto_approve=True,
                       scratch_root=tmp_path / "scratch", conversation=Conversation())


def _finish(server):
    server._worker.join(5)
    if getattr(server, "_brief_thread", None):
        server._brief_thread.join(5)


def _answer(*a, **k):
    return RunResult(answer="Here is what the file says.", stats=RunStats())


def test_only_models_this_process_used_and_still_loaded_are_released():
    ollama._sticky_ctx.update({"gemma3:27b": 16384, "qwen3-coder:30b": 8192})
    client = MagicMock()
    with patch.object(ollama, "resident_models", return_value={"gemma3:27b", "someone-elses:7b"}), \
         patch.object(ollama.httpx, "Client") as make:
        make.return_value.__enter__.return_value = client
        assert ollama.release_models() == ["gemma3:27b"]
    client.post.assert_called_once_with("/api/generate", json={"model": "gemma3:27b", "keep_alive": "3m"})


def test_releasing_never_raises_when_ollama_is_away():
    ollama._sticky_ctx["gemma3:27b"] = 8192
    with patch.object(ollama, "resident_models", return_value=None):
        assert ollama.release_models("0") == []


def test_the_idle_grace_can_be_changed(monkeypatch):
    monkeypatch.setenv(ollama.IDLE_KEEP_ENV_VAR, "0")
    assert ollama.idle_keep() == "0"


def test_after_a_task_with_nothing_queued_the_models_are_released(tmp_path):
    server = _server(tmp_path, _answer)
    with patch.object(ollama, "release_models") as release:
        server.handle({"type": "user_message", "text": "can you read what is in the text file"})
        _finish(server)
    assert release.called


def test_a_task_that_changed_nothing_runs_no_local_follow_up(tmp_path):
    server = _server(tmp_path, _answer)
    with patch("localforge.serve.memory.reconcile_open_items") as reconcile, \
         patch("localforge.serve.brief.evolve_goal") as evolve, patch.object(ollama, "release_models"):
        server.handle({"type": "user_message", "text": "can you read what is in the text file"})
        _finish(server)
    assert not reconcile.called and not evolve.called


def test_models_stay_loaded_while_another_task_waits(tmp_path):
    server = _server(tmp_path, _answer)
    server._queue.append(("next task", None))
    with patch.object(ollama, "release_models") as release:
        server._settle_models()
    assert not release.called
