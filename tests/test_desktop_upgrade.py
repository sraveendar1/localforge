"""/upgrade in the desktop app: check whether a better open-weight model fits this machine, then
(on request) download it and remove the one LocalForge installed that nothing uses any more."""
import io
import json
import threading

import pytest

import localforge.serve as serve_module
from localforge import model_fit, trust, upgrades
from localforge.hardware import HardwareProfile
from localforge.orchestrator import Conversation
from localforge.serve import StdioServer


def _hw():
    from localforge.hardware import GPU

    return HardwareProfile(os="Darwin", arch="arm64", cpu_cores=12, ram_gb=48, free_disk_gb=200.0,
                           gpus=[GPU(name="Apple M", vram_gb=36, backend="metal")], memory_bandwidth_gbps=273)


def _server(tmp_path):
    out = io.StringIO()
    (tmp_path / "scratch").mkdir(exist_ok=True)
    trust.trust(tmp_path)
    return StdioServer(tmp_path, "claude-opus-5", None, out=out, run_fn=lambda *a, **k: None, scratch_root=tmp_path / "scratch", conversation=Conversation()), out


def _events(out, kind):
    return [e for e in (json.loads(l) for l in out.getvalue().splitlines() if l.strip()) if e["type"] == kind]


@pytest.fixture
def fake(monkeypatch):
    state = {"installed": {"qwen2.5-coder:7b": 4.7}, "pulled": [], "deleted": [], "running": True, "fail": False}
    monkeypatch.setattr(serve_module.OllamaBackend, "is_running", lambda self: state["running"])
    monkeypatch.setattr(serve_module.OllamaBackend, "list_installed", lambda self: [{"name": n, "size": int(g * 1e9)} for n, g in state["installed"].items()])

    def ensure(self, name, on_progress=None):
        if state["fail"]:
            raise RuntimeError("network down")
        state["pulled"].append(name)
        state["installed"][name] = 19.0

    monkeypatch.setattr(serve_module.OllamaBackend, "ensure_available", ensure)
    monkeypatch.setattr(serve_module.OllamaBackend, "delete", lambda self, name: (state["deleted"].append(name), state["installed"].pop(name, None)))
    monkeypatch.setattr(model_fit, "installed_sizes", lambda: dict(state["installed"]))
    monkeypatch.setattr(serve_module, "detect_hardware", lambda: _hw())
    monkeypatch.setattr(model_fit, "download_problem", lambda name: None)
    return state


def test_check_reports_a_better_model_and_what_it_would_remove(tmp_path, fake):
    upgrades.mark_managed("qwen2.5-coder:7b")
    server, out = _server(tmp_path)
    server._upgrade_check(say=True)
    plan = _events(out, "upgrade_plan")[-1]
    assert plan["ok"] and not plan["empty"]
    assert plan["upgrades"] and plan["upgrades"][0]["old"] == "qwen2.5-coder:7b"
    assert "qwen2.5-coder:7b" in plan["remove"]
    assert any("Upgrade plan" in e["text"] and "/upgrade now" in e["text"] for e in _events(out, "system_text"))


def test_apply_downloads_first_then_removes_what_localforge_installed(tmp_path, fake):
    upgrades.mark_managed("qwen2.5-coder:7b")
    server, out = _server(tmp_path)
    server._upgrade_apply()
    new = fake["pulled"]
    assert new and fake["deleted"] == ["qwen2.5-coder:7b"]
    result = _events(out, "upgrade_result")[-1]
    assert result["ok"] and "removed qwen2.5-coder:7b" in result["message"]


def test_a_failed_download_removes_nothing(tmp_path, fake):
    upgrades.mark_managed("qwen2.5-coder:7b")
    fake["fail"] = True
    server, out = _server(tmp_path)
    server._upgrade_apply()
    assert fake["deleted"] == []
    result = _events(out, "upgrade_result")[-1]
    assert not result["ok"] and "Nothing was removed" in result["message"]


def test_the_replaced_model_is_removed_even_if_the_user_installed_it(tmp_path, fake):
    server, out = _server(tmp_path)  # not marked as managed: the upgrade replaces it, so it goes
    server._upgrade_apply()
    assert fake["deleted"] == ["qwen2.5-coder:7b"]
    assert upgrades.replacement_for("qwen2.5-coder:7b") == fake["pulled"][0]


def test_removal_waits_while_a_task_is_running(tmp_path, fake, monkeypatch):
    upgrades.mark_managed("qwen2.5-coder:7b")
    server, out = _server(tmp_path)
    monkeypatch.setattr(StdioServer, "busy", property(lambda self: True))
    server._upgrade_apply()
    assert fake["deleted"] == []
    assert "left qwen2.5-coder:7b in place" in _events(out, "upgrade_result")[-1]["message"]


def test_ollama_not_running_is_said_plainly(tmp_path, fake):
    fake["running"] = False
    server, out = _server(tmp_path)
    server._upgrade_check(say=True)
    assert not _events(out, "upgrade_plan")[-1]["ok"]
    assert any("Ollama isn't running" in e["text"] for e in _events(out, "system_text"))


def test_slash_upgrade_answers_in_the_chat_and_now_applies(tmp_path, fake):
    upgrades.mark_managed("qwen2.5-coder:7b")
    server, out = _server(tmp_path)
    server.handle_upgrade_command("")
    server.handle_upgrade_command("now")
    for t in threading.enumerate():
        if t is not threading.current_thread() and t.daemon:
            t.join(timeout=5)
    texts = " ".join(e["text"] for e in _events(out, "system_text"))
    assert "Checking whether a better" in texts and "Upgrading local models" in texts
    assert fake["deleted"] == ["qwen2.5-coder:7b"]


# --- removing a model by hand (LLM Upgrades → Installed models) --------------------------------

def _rows(out):
    return {r["name"]: r for r in _events(out, "installed_models")[-1]["models"]}


def test_installed_models_lists_size_and_what_uses_each(tmp_path, fake):
    fake["installed"]["llama3.2:3b"] = 2.0
    server, out = _server(tmp_path)
    server._emit_installed_models()
    rows = _rows(out)
    assert rows["qwen2.5-coder:7b"]["size_gb"] == 4.7 and any(u.startswith("coding") for u in rows["qwen2.5-coder:7b"]["uses"])
    assert rows["llama3.2:3b"]["blocked"] is None


def test_an_unused_model_is_removed_and_its_space_reported(tmp_path, fake):
    fake["installed"]["llama3.2:3b"] = 2.0
    upgrades.mark_managed("llama3.2:3b")
    server, out = _server(tmp_path)
    server._delete_model("llama3.2:3b")
    result = _events(out, "delete_result")[-1]
    assert result["ok"] and "2 GB" in result["message"] and fake["deleted"] == ["llama3.2:3b"]
    assert "llama3.2:3b" not in upgrades.managed()
    assert "llama3.2:3b" not in _rows(out)


def test_a_model_the_automatic_choice_uses_can_go_and_says_what_happens(tmp_path, fake):
    server, out = _server(tmp_path)
    server._delete_model("qwen2.5-coder:7b")
    result = _events(out, "delete_result")[-1]
    assert result["ok"] and "another installed model" in result["message"]


def test_a_model_chosen_for_a_role_is_kept_until_the_role_changes(tmp_path, fake, monkeypatch):
    from localforge import delegate_target
    monkeypatch.setenv(delegate_target.TARGET_ENV_VARS["docs"], "ollama:qwen2.5-coder:7b")
    server, out = _server(tmp_path)
    server._delete_model("qwen2.5-coder:7b")
    result = _events(out, "delete_result")[-1]
    assert not result["ok"] and "docs" in result["message"] and not fake["deleted"]


def test_the_local_planner_and_decision_model_are_kept(tmp_path, fake, monkeypatch):
    from localforge import config
    fake["installed"]["gemma3:12b"] = 8.1
    fake["installed"]["atla/selene-mini"] = 4.9
    monkeypatch.setenv(config.FRONTIER_MODEL_ENV_VAR, "ollama/gemma3:12b")
    monkeypatch.setenv(config.DECISION_MODEL_ENV_VAR, "atla/selene-mini")
    server, out = _server(tmp_path)
    server._delete_model("gemma3:12b")
    assert "planner" in _events(out, "delete_result")[-1]["message"]
    server._delete_model("atla/selene-mini")
    assert "Decision" in _events(out, "delete_result")[-1]["message"]
    assert not fake["deleted"]


def test_nothing_is_removed_while_a_task_runs(tmp_path, fake, monkeypatch):
    server, out = _server(tmp_path)
    monkeypatch.setattr(StdioServer, "busy", property(lambda self: True))
    server._delete_model("qwen2.5-coder:7b")
    assert "task is running" in _events(out, "delete_result")[-1]["message"] and not fake["deleted"]


def test_removing_a_model_that_isnt_there_says_so(tmp_path, fake):
    server, out = _server(tmp_path)
    server._delete_model("nope:1b")
    assert "isn't installed" in _events(out, "delete_result")[-1]["message"]


# --- removal after an upgrade is reported truthfully ------------------------------------------------

def test_a_failed_delete_says_why_instead_of_blaming_a_running_task(tmp_path, fake, monkeypatch):
    upgrades.mark_managed("qwen2.5-coder:7b")

    def refuse(self, name):
        raise RuntimeError("model is in use by another process")

    monkeypatch.setattr(serve_module.OllamaBackend, "delete", refuse)
    server, out = _server(tmp_path)
    server._upgrade_apply()
    result = _events(out, "upgrade_result")[-1]
    assert not result["ok"] and "couldn't remove qwen2.5-coder:7b (model is in use by another process)" in result["message"]
    assert "a task is running" not in result["message"]


def test_a_model_ollama_still_lists_is_not_claimed_as_removed(tmp_path, fake, monkeypatch):
    upgrades.mark_managed("qwen2.5-coder:7b")
    monkeypatch.setattr(serve_module.OllamaBackend, "delete", lambda self, name: None)  # "succeeds" but nothing goes
    server, out = _server(tmp_path)
    server._upgrade_apply()
    result = _events(out, "upgrade_result")[-1]
    assert "Ollama still lists it" in result["message"] and "removed qwen2.5-coder:7b" not in result["message"]


def test_after_an_upgrade_the_installed_list_is_refreshed_and_space_is_what_was_freed(tmp_path, fake):
    upgrades.mark_managed("qwen2.5-coder:7b")
    server, out = _server(tmp_path)
    server._upgrade_apply()
    rows = {r["name"] for r in _events(out, "installed_models")[-1]["models"]}
    assert "qwen2.5-coder:7b" not in rows and fake["pulled"][0] in rows
    assert "~4.7 GB freed" in _events(out, "upgrade_result")[-1]["message"]


def test_ollama_delete_uses_the_current_field_and_treats_gone_as_removed(monkeypatch):
    from localforge.backends import ollama as ol
    sent = []

    class Resp:
        def __init__(self, code):
            self.status_code, self.text = code, '{"error":"model \'x\' not found"}'

        def json(self):
            return {"error": "model 'x' not found"}

    class Client:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def request(self, method, path, json):
            sent.append(json)
            return Resp(404)

    monkeypatch.setattr(ol.OllamaBackend, "_client", lambda self: Client())
    ol.OllamaBackend().delete("x:1b")  # already gone: no error
    assert sent == [{"model": "x:1b"}]
