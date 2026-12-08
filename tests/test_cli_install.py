"""One-click install of each provider's own tool (Claude Code, Codex, the Gemini CLI), cancelling a
model download, and the role tags shown next to models. Network and installers are stand-ins."""
import hashlib
import io
import json
import tarfile
import threading
import types
from pathlib import Path

import pytest

from localforge import cli_install, serve, trust
from localforge.orchestrator import Conversation


def _tgz(name: str, payload: bytes) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        info = tarfile.TarInfo(name)
        info.size = len(payload)
        t.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


class Client:
    def __init__(self, routes):
        self.routes, self.urls = routes, []

    def get(self, url, **k):
        self.urls.append(url)
        status, body, final = self.routes[url]
        resp = types.SimpleNamespace(status_code=status, content=body if isinstance(body, bytes) else b"", text=body if isinstance(body, str) else "",
                                     url=types.SimpleNamespace(scheme="https", __str__=lambda self: final))
        resp.url = type("U", (), {"scheme": "https", "__str__": lambda self: final})()
        resp.json = lambda: json.loads(body)
        return resp

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(cli_install, "_home", lambda: tmp_path)
    monkeypatch.setattr(cli_install.shutil, "which", lambda name: None)
    return tmp_path


def test_codex_asset_names_match_openais_release(monkeypatch):
    for system, machine, want in [("Darwin", "arm64", "codex-aarch64-apple-darwin.tar.gz"), ("Darwin", "x86_64", "codex-x86_64-apple-darwin.tar.gz"),
                                  ("Linux", "x86_64", "codex-x86_64-unknown-linux-musl.tar.gz"), ("Windows", "AMD64", "codex-x86_64-pc-windows-msvc.exe.zip")]:
        monkeypatch.setattr(cli_install.platform, "system", lambda s=system: s)
        monkeypatch.setattr(cli_install.platform, "machine", lambda m=machine: m)
        assert cli_install.codex_asset() == want


def _codex_routes(data, digest):
    asset = "codex-aarch64-apple-darwin.tar.gz"
    api = json.dumps({"assets": [{"name": asset, "digest": f"sha256:{digest}"}]})
    return {cli_install.CODEX_API: (200, api, cli_install.CODEX_API), cli_install.CODEX_RELEASE + asset: (200, data, "https://github.com/x")}


def test_codex_is_installed_from_the_release_after_the_checksum_matches(home, monkeypatch):
    monkeypatch.setattr(cli_install.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(cli_install.platform, "machine", lambda: "arm64")
    data = _tgz("codex-aarch64-apple-darwin", b"#!fake codex")
    monkeypatch.setattr(cli_install, "_client", lambda: Client(_codex_routes(data, hashlib.sha256(data).hexdigest())))
    path = cli_install.install("openai", lambda line: None)
    assert Path(path) == home / ".local" / "bin" / "codex" and Path(path).read_bytes() == b"#!fake codex"
    assert Path(path).stat().st_mode & 0o111


def test_a_codex_download_that_doesnt_match_is_refused(home, monkeypatch):
    monkeypatch.setattr(cli_install.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(cli_install.platform, "machine", lambda: "arm64")
    data = _tgz("codex-aarch64-apple-darwin", b"tampered")
    monkeypatch.setattr(cli_install, "_client", lambda: Client(_codex_routes(data, "0" * 64)))
    with pytest.raises(cli_install.InstallError, match="checksum"):
        cli_install.install("openai", lambda line: None)
    assert not (home / ".local" / "bin" / "codex").exists()


def test_an_archive_entry_with_a_path_is_never_written_there(home, monkeypatch):
    data = _tgz("../../evil", b"x")
    with pytest.raises(cli_install.InstallError, match="didn't contain"):
        cli_install._member(data, "codex-aarch64-apple-darwin.tar.gz")


def test_claude_code_runs_anthropics_installer_only_from_anthropic(home, monkeypatch):
    monkeypatch.setattr(cli_install.platform, "system", lambda: "Darwin")
    ran = []

    def fake_run(cmd, on_line, what):
        ran.append(cmd)
        (home / ".local" / "bin").mkdir(parents=True)
        (home / ".local" / "bin" / "claude").write_text("")

    monkeypatch.setattr(cli_install, "_run", fake_run)
    monkeypatch.setattr(cli_install, "_client", lambda: Client({cli_install.CLAUDE_SH: (200, "#!/bin/bash\necho hi", "https://downloads.claude.ai/x/bootstrap.sh")}))
    assert cli_install.install("anthropic", lambda line: None).endswith("claude")
    assert ran and ran[0][-1].endswith("install.sh")

    monkeypatch.setattr(cli_install, "_client", lambda: Client({cli_install.CLAUDE_SH: (200, "#!/bin/bash", "https://evil.example.com/x.sh")}))
    with pytest.raises(cli_install.InstallError, match="unexpected place"):
        cli_install._install_claude(lambda line: None)


def test_gemini_needs_node_and_says_where_to_get_it(home, monkeypatch):
    with pytest.raises(cli_install.InstallError, match="Node.js 20"):
        cli_install.install("gemini", lambda line: None)


def test_gemini_installs_with_npm_into_the_home_folder(home, monkeypatch):
    monkeypatch.setattr(cli_install.shutil, "which", lambda name: f"/usr/bin/{name}" if name in ("node", "npm") else None)
    monkeypatch.setattr(cli_install.subprocess, "run", lambda *a, **k: types.SimpleNamespace(stdout="v22.3.0"))
    ran = []

    def fake_run(cmd, on_line, what):
        ran.append(cmd)
        (home / ".local" / "bin").mkdir(parents=True)
        (home / ".local" / "bin" / "gemini").write_text("")

    monkeypatch.setattr(cli_install, "_run", fake_run)
    cli_install.install("gemini", lambda line: None)
    assert ran[0][:3] == ["/usr/bin/npm", "install", "-g"] and str(home / ".local") in ran[0] and "@google/gemini-cli" in ran[0]


def _server(tmp_path):
    out = io.StringIO()
    (tmp_path / "scratch").mkdir(exist_ok=True)
    trust.trust(tmp_path)
    return serve.StdioServer(tmp_path, "", None, out=out, run_fn=lambda *a, **k: None, scratch_root=tmp_path / "scratch", conversation=Conversation()), out


def _events(out, kind):
    return [e for e in (json.loads(l) for l in out.getvalue().splitlines() if l.strip()) if e["type"] == kind]


def test_the_app_installs_then_goes_on_to_sign_in(tmp_path, monkeypatch):
    server, out = _server(tmp_path)
    monkeypatch.setattr(cli_install, "install", lambda provider, on_line: (on_line("working"), "/x/claude")[1])
    signed = []
    monkeypatch.setattr(server, "_use_login", lambda provider: signed.append(provider))
    server._install_cli("anthropic")
    assert [e["state"] for e in _events(out, "cli_install")] == ["installing", "installing", "done"]
    assert signed == ["anthropic"]


def test_a_failed_install_says_why_and_doesnt_sign_in(tmp_path, monkeypatch):
    server, out = _server(tmp_path)

    def fail(provider, on_line):
        raise cli_install.InstallError("The Gemini CLI needs Node.js 20 or newer, which isn't installed.")

    monkeypatch.setattr(cli_install, "install", fail)
    monkeypatch.setattr(server, "_use_login", lambda provider: pytest.fail("signed in after a failed install"))
    server._install_cli("gemini")
    assert _events(out, "cli_install")[-1]["state"] == "failed"
    assert "Node.js" in _events(out, "setup_result")[-1]["message"]


def test_a_download_can_be_cancelled(tmp_path, monkeypatch):
    server, out = _server(tmp_path)
    monkeypatch.setattr(serve.model_fit, "download_problem", lambda name: None)
    started = threading.Event()

    class Ollama:
        def is_running(self):
            return True

        def ensure_available(self, name, on_progress=None):
            for i in range(1000):
                on_progress({"status": "downloading", "completed": i, "total": 1000})
                started.set()
                threading.Event().wait(0.01)

    monkeypatch.setattr(serve, "OllamaBackend", Ollama)
    t = threading.Thread(target=server._pull_model, args=("gemma3:12b", None, "orchestrator"))
    t.start()
    assert started.wait(5)
    server.handle({"type": "cancel_pull", "model": "gemma3:12b"})
    t.join(5)
    result = _events(out, "pull_result")[-1]
    assert result["cancelled"] and not result["ok"] and "Nothing was installed" in result["message"]
    assert "gemma3:12b" not in serve.StdioServer._pulling


def test_models_say_what_they_are_for():
    assert serve._model_roles("qwen2.5-coder:7b") == ["Planning", "Coding"]
    assert serve._model_roles("qwen2.5-coder:3b") == ["Planning (small)", "Coding"]
    assert serve._model_roles("gemma3:12b") == ["Planning", "Writing & docs", "General"]


# --- "Set it all up for me" with free models ------------------------------------------------

def _auto(tmp_path, monkeypatch, installed=(), pull_ok=True):
    server, out = _server(tmp_path)
    entry = lambda name: types.SimpleNamespace(name=name)
    monkeypatch.setattr(serve, "OllamaBackend", lambda: types.SimpleNamespace(is_running=lambda: True))
    monkeypatch.setattr(serve, "_installed_model_names", lambda o: set(installed))
    monkeypatch.setattr(serve, "recommendations", lambda hw, installed=None: {"coding": entry("qwen2.5-coder:7b"), "docs": entry("qwen2.5-coder:7b"), "general": entry("qwen2.5-coder:7b")})
    pulled, chosen = [], []
    monkeypatch.setattr(server, "_pull_model", lambda name, use_as, ctx="": (pulled.append((name, ctx)), pull_ok)[1])
    monkeypatch.setattr(server, "_choose_orchestrator", lambda model, typed=False: chosen.append(model))
    monkeypatch.setattr(server, "_emit_advanced_model", lambda: None)  # the panel refresh: covered elsewhere
    server._auto_free_setup()
    return out, pulled, chosen


def test_set_it_all_up_downloads_once_and_makes_it_the_planner(tmp_path, monkeypatch):
    out, pulled, chosen = _auto(tmp_path, monkeypatch)
    assert pulled == [("qwen2.5-coder:7b", "auto-setup")]  # one shared model, downloaded once
    assert chosen == ["ollama/qwen2.5-coder:7b"]
    states = [e["state"] for e in _events(out, "auto_setup")]
    assert states == ["downloading", "done"]
    assert "free" in _events(out, "auto_setup")[-1]["message"]


def test_nothing_is_downloaded_when_its_already_there(tmp_path, monkeypatch):
    out, pulled, chosen = _auto(tmp_path, monkeypatch, installed=("qwen2.5-coder:7b",))
    assert pulled == [] and chosen == ["ollama/qwen2.5-coder:7b"]


def test_a_failed_download_stops_without_choosing_a_planner(tmp_path, monkeypatch):
    out, pulled, chosen = _auto(tmp_path, monkeypatch, pull_ok=False)
    assert chosen == [] and _events(out, "auto_setup")[-1]["state"] == "failed"


def test_set_it_all_up_needs_ollama(tmp_path, monkeypatch):
    server, out = _server(tmp_path)
    monkeypatch.setattr(serve, "OllamaBackend", lambda: types.SimpleNamespace(is_running=lambda: False))
    server._auto_free_setup()
    assert "Ollama isn't running" in _events(out, "auto_setup")[-1]["message"]
