"""End to end with an open-weight planner: the real app backend (serve.StdioServer), the real
orchestrator loop, the real local transport and dispatcher, talking HTTP to a stand-in Ollama server
that answers the way a small local model does -- including its usual slips: reaching for a build
tool before a plan is approved, writing `final_answer:` as a label instead of JSON, and copying the
transcript's format.

Reported (with screenshots): with qwen3-coder:30b planning, the model said "I don't have write
permissions" and stopped; "Yes" / "I will give you write permissions" were planned again and blocked
again; the build was one long conversation. This checks the whole path now: plan -> approve (auto)
-> the plan built step by step, independent steps side by side, files really written.

No real model can be downloaded in the test environment, so the model's replies are scripted; every
other layer is the real code.
"""

from __future__ import annotations

import io
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from localforge import config, local_transport, orchestrator, serve as serve_module, trust
from localforge.backends import ollama
from localforge.hardware import GPU, HardwareProfile
from localforge.orchestrator import Conversation

MODEL = "qwen3-coder:30b"
MAC = HardwareProfile(os="Darwin", arch="arm64", cpu_cores=16, ram_gb=64, free_disk_gb=500,
                      gpus=[GPU(name="Apple M4 Max", vram_gb=48, backend="metal")], memory_bandwidth_gbps=546)

PLAN = """final_answer: ## Proposed plan
**Goal:** a small greeting library with docs
**Steps:**
1. Create greet.py with a greet(name) function
2. Write README.md describing greet.py [independent]
3. Write CHANGELOG.md with a first entry [independent]
**Checks:** read the files back"""


class Ollama:
    """What the stand-in server saw and how busy it was."""

    def __init__(self):
        self.chats: list[str] = []
        self.generates: list[str] = []
        self.active = 0
        self.max_active = 0
        self.lock = threading.Lock()
        self.broken_writes: dict[str, int] = {}  # file -> how many writes to botch


def _planner_reply(prompt: str) -> str:
    """A small model's next move, read off the prompt like a model would."""
    convo = prompt.split("Conversation so far:", 1)[-1]
    step = re.search(r"Do step (\d+) of \d+ now, and only this step: (.+)", convo)
    if step:
        title = step.group(2)
        path = re.search(r"([\w-]+\.(?:py|md))", title).group(1)
        tool = "delegate_coding_task" if path.endswith(".py") else "delegate_docs_task"
        if f"{path}" in convo.split("[tool result]", 1)[-1] and "[tool result]" in convo:
            return json.dumps({"final_answer": f"Created {path} and read it back."})
        return json.dumps({"tool_calls": [{"name": tool, "arguments": {"instructions": title, "path": path}}]})
    if "Plan first." in prompt:
        if "Not run yet" not in convo:
            # the classic slip: straight to building
            return json.dumps({"tool_calls": [{"name": "delegate_coding_task", "arguments": {"instructions": "write greet.py", "path": "greet.py"}}]})
        return PLAN  # not JSON, and with a "final_answer:" label
    return json.dumps({"final_answer": "Done."})


def _writer_reply(prompt: str, state: "Ollama | None" = None) -> str:
    for name, left in (state.broken_writes if state else {}).items():
        if left and name in prompt:
            state.broken_writes[name] = left - 1
            return "Sorry, I can't help with that."  # no code block: nothing can be written

    if "greet.py" in prompt and "README" not in prompt.split("Write the complete")[0][-400:]:
        body = 'def greet(name: str) -> str:\n    return f"Hello, {name}!"\n'
        return f"```python\n{body}```\nNOTES: none"
    if "CHANGELOG" in prompt:
        return "```markdown\n# Changelog\n\n- First version of greet.\n```\nNOTES: none"
    return "```markdown\n# greet\n\nA tiny library: `greet(name)` returns a greeting.\n```\nNOTES: none"


def _server(state: Ollama):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, code, data):
            body = json.dumps(data).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/api/version":
                return self._json(200, {"version": "0.40.0"})
            if self.path == "/api/tags":
                return self._json(200, {"models": [{"name": MODEL, "size": int(18.6e9), "modified_at": "2026-12-01"}]})
            if self.path == "/api/ps":
                return self._json(200, {"models": [{"name": MODEL}]})
            return self._json(404, {"error": "not found"})

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            if self.path == "/api/show":
                return self._json(200, {"model_info": {"qwen3moe.context_length": 262144}})
            if self.path not in ("/api/chat", "/api/generate"):
                return self._json(404, {"error": "not found"})
            if self.path == "/api/generate" and "prompt" not in body:
                return self._json(200, {"done": True})  # a keep_alive update
            with state.lock:
                state.active += 1
                state.max_active = max(state.max_active, state.active)
            try:
                time.sleep(0.15)  # long enough for side-by-side calls to overlap
                if self.path == "/api/chat":
                    prompt = body["messages"][-1]["content"]
                    state.chats.append(prompt)
                    reply = _planner_reply(prompt)
                    data = {"message": {"role": "assistant", "content": reply}, "done": True, "eval_count": 20, "prompt_eval_count": 100}
                else:
                    state.generates.append(body["prompt"])
                    data = {"response": _writer_reply(body["prompt"], state), "done": True, "done_reason": "stop", "eval_count": 30}
            finally:
                with state.lock:
                    state.active -= 1
            if body.get("stream"):
                line = json.dumps({**data, "done": True}).encode() + b"\n"
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.send_header("Content-Length", str(len(line)))
                self.end_headers()
                self.wfile.write(line)
                return
            return self._json(200, data)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


@pytest.fixture
def stand_in(monkeypatch, tmp_path):
    state = Ollama()
    httpd = _server(state)
    url = f"http://127.0.0.1:{httpd.server_port}"
    monkeypatch.setattr(ollama, "OLLAMA_BASE_URL", url)
    monkeypatch.setattr(local_transport, "OLLAMA_BASE_URL", url)
    monkeypatch.setattr(ollama.OllamaBackend.__init__, "__defaults__", (url, 300.0))
    from localforge.backends import BACKENDS
    monkeypatch.setattr(BACKENDS["ollama"], "base_url", url)
    for module in (orchestrator, serve_module):
        monkeypatch.setattr(module, "detect_hardware", lambda: MAC)
    monkeypatch.setattr(local_transport, "_windows", {})
    monkeypatch.setattr(ollama, "_sticky_ctx", {})
    monkeypatch.setattr(ollama, "_trained_context", {})
    monkeypatch.setenv(config.FRONTIER_MODEL_ENV_VAR, f"ollama/{MODEL}")
    monkeypatch.setenv("LOCALFORGE_JUDGE", "off")
    yield state
    httpd.shutdown()


def _events(out, kind=None):
    ev = [json.loads(l) for l in out.getvalue().splitlines() if l.strip()]
    return [e for e in ev if kind is None or e["type"] == kind]


def _wait_idle(server, timeout=30):
    end = time.time() + timeout
    while time.time() < end:
        worker = server._worker
        if worker is not None and worker.is_alive():
            worker.join(0.2)
            continue
        brief = getattr(server, "_brief_thread", None)
        if brief is not None and brief.is_alive():
            brief.join(0.2)
            continue
        time.sleep(0.3)  # an auto-approved plan starts its build just after the planning run ends
        if not (server._worker and server._worker.is_alive()):
            return
    raise AssertionError("the app never went idle")


def _app(tmp_path, auto=True):
    project = tmp_path / "proj"
    project.mkdir()
    trust.trust(project)
    out = io.StringIO()
    (tmp_path / "scratch").mkdir()
    server = serve_module.StdioServer(project, f"ollama/{MODEL}", None, out=out, auto_approve=auto,
                                      scratch_root=tmp_path / "scratch", conversation=Conversation())
    return server, out, project


def test_plan_then_a_step_by_step_build_with_an_open_weight_planner(stand_in, tmp_path):
    server, out, project = _app(tmp_path)
    server.handle({"type": "user_message", "text": "Build me a small greeting library with a README and a changelog"})
    _wait_idle(server)

    errors = _events(out, "error")
    assert not errors, errors
    # planned first: the early build attempt was refused, the plan shown (label stripped), auto-approved
    first = _events(out, "run_finished")[0]
    assert first["answer"].startswith("## Proposed plan") and "final_answer:" not in first["answer"]
    assert any(e["kind"] == "plan" for e in _events(out, "approval_auto"))
    assert "Not run yet" in stand_in.chats[1] and "not a permissions problem" in stand_in.chats[1]

    # built step by step, files really written
    assert (project / "greet.py").read_text().startswith("def greet(name: str)")
    assert (project / "README.md").read_text().startswith("# greet")
    assert (project / "CHANGELOG.md").read_text().startswith("# Changelog")
    final = _events(out, "run_finished")[-1]
    assert final["answer"].startswith("Built the plan: all 3 steps are done."), final["answer"]
    todos = _events(out, "todos_updated")[-1]["todos"]
    assert [t["status"] for t in todos] == ["completed"] * 3

    # each step got a small, fresh context: the plan, what's done, its own step -- not the whole history
    step_prompts = [c for c in stand_in.chats if "Do step" in c]
    assert step_prompts and all("Build me a small greeting library" not in c.split("Conversation so far:")[-1] for c in step_prompts)
    step3 = next(c for c in step_prompts if "Do step 3" in c)
    assert "Step 1 (Create greet.py" in step3  # knows what came before

    # the two independent docs steps ran side by side on the one model
    assert stand_in.max_active >= 2

    # past tool calls are replayed in the protocol's own JSON, never "[requested: ...]"
    assert not any("[requested:" in c for c in stand_in.chats)
    assert any('{"tool_calls": [{"name": "delegate_' in c for c in stand_in.chats)


def test_a_yes_after_the_build_is_not_blocked_by_a_new_plan(stand_in, tmp_path):
    server, out, _ = _app(tmp_path)
    server.handle({"type": "user_message", "text": "Build me a small greeting library with a README and a changelog"})
    _wait_idle(server)
    before = len(stand_in.chats)
    server.handle({"type": "user_message", "text": "Yes"})
    _wait_idle(server)
    later = stand_in.chats[before:]
    assert later and not any("Plan first." in c for c in later)  # carried on, not re-gated


def test_a_step_that_says_done_but_wrote_nothing_is_retried(stand_in, tmp_path):
    stand_in.broken_writes["CHANGELOG"] = 2  # the first attempt's write (and its own retry) fail
    server, out, project = _app(tmp_path)
    server.handle({"type": "user_message", "text": "Build me a small greeting library with a README and a changelog"})
    _wait_idle(server)
    assert (project / "CHANGELOG.md").exists()
    assert _events(out, "run_finished")[-1]["answer"].startswith("Built the plan: all 3 steps are done.")


def test_a_step_that_keeps_failing_stops_the_build_and_continue_retries_it(stand_in, tmp_path):
    stand_in.broken_writes["greet.py"] = 99
    server, out, project = _app(tmp_path)
    server.handle({"type": "user_message", "text": "Build me a small greeting library with a README and a changelog"})
    _wait_idle(server)
    answer = _events(out, "run_finished")[-1]["answer"]
    assert answer.startswith("Stopped at step 1 of 3"), answer
    assert not (project / "README.md").exists()  # nothing built on top of the broken step
    assert [t["status"] for t in _events(out, "todos_updated")[-1]["todos"]] == ["pending", "pending", "pending"]

    stand_in.broken_writes["greet.py"] = 0
    server.handle({"type": "user_message", "text": "continue"})
    _wait_idle(server)
    assert (project / "greet.py").exists() and (project / "README.md").exists()
    assert _events(out, "run_finished")[-1]["answer"].startswith("Built the plan: all 3 steps are done.")


def test_after_the_build_the_projects_own_checks_run_and_pass(stand_in, tmp_path, monkeypatch):
    from localforge import checks

    monkeypatch.setattr(checks, "detect", lambda root: "python3 -c \"import greet; assert greet.greet('x') == 'Hello, x!'\"")
    server, out, project = _app(tmp_path)
    server.handle({"type": "user_message", "text": "Build me a small greeting library with a README and a changelog"})
    _wait_idle(server)
    answer = _events(out, "run_finished")[-1]["answer"]
    assert "✓ Checked" in answer, answer
    assert not _events(out, "attention")
