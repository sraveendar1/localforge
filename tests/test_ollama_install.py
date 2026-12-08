"""One-click Ollama install: the release's own checksum decides, nothing is installed on a
mismatch, an app-only Mac install still counts as installed, and the desktop protocol reports
progress and the outcome. The network and the installers are stand-ins: nothing is downloaded."""
import hashlib
import io
import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from localforge import ollama_install, trust
from localforge.orchestrator import Conversation
from localforge.serve import StdioServer

PAYLOAD = b"pretend this is Ollama" * 1000


class FakeResp:
    def __init__(self, status=200, text="", body=b""):
        self.status_code, self.text, self._body = status, text, body
        self.headers = {"content-length": str(len(body))}

    def iter_bytes(self, n):
        for i in range(0, len(self._body), n):
            yield self._body[i:i + n]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeClient:
    def __init__(self, sums, body=PAYLOAD):
        self.sums, self.body, self.urls = sums, body, []

    def get(self, url):
        self.urls.append(url)
        return FakeResp(200 if self.sums is not None else 404, self.sums or "")

    def stream(self, method, url):
        self.urls.append(url)
        return FakeResp(200, body=self.body)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _sums(name, data=PAYLOAD):
    return f"{hashlib.sha256(b'other').hexdigest()}  ./OllamaSetup.exe\n{hashlib.sha256(data).hexdigest()}  ./{name}\n"


def test_a_download_that_matches_the_published_checksum_is_kept(tmp_path, monkeypatch):
    client = FakeClient(_sums("Ollama-darwin.zip"))
    monkeypatch.setattr(ollama_install, "_client", lambda: client)
    seen = []
    ollama_install.download("Ollama-darwin.zip", tmp_path / "o.zip", seen.append)
    assert (tmp_path / "o.zip").read_bytes() == PAYLOAD
    assert seen[-1]["state"] == "verifying"
    assert all(u.startswith("https://github.com/ollama/ollama/releases/latest/download/") for u in client.urls)


def test_a_download_that_doesnt_match_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(ollama_install, "_client", lambda: FakeClient(_sums("Ollama-darwin.zip", b"something else")))
    with pytest.raises(ollama_install.InstallError, match="checksum"):
        ollama_install.download("Ollama-darwin.zip", tmp_path / "o.zip", lambda p: None)


def test_no_published_checksum_means_no_install(tmp_path, monkeypatch):
    monkeypatch.setattr(ollama_install, "_client", lambda: FakeClient("abc  ./SomethingElse.zip\n"))
    with pytest.raises(ollama_install.InstallError, match="doesn't list a checksum"):
        ollama_install.download("Ollama-darwin.zip", tmp_path / "o.zip", lambda p: None)
    monkeypatch.setattr(ollama_install, "_client", lambda: FakeClient(None))
    with pytest.raises(ollama_install.InstallError, match="checksums"):
        ollama_install.download("Ollama-darwin.zip", tmp_path / "o.zip", lambda p: None)


def test_the_right_file_for_each_computer(monkeypatch):
    monkeypatch.setattr(ollama_install.sys, "platform", "darwin")
    assert ollama_install.asset()[0] == "Ollama-darwin.zip"
    monkeypatch.setattr(ollama_install.sys, "platform", "linux")
    monkeypatch.setattr(ollama_install.os, "name", "posix")
    monkeypatch.setattr(ollama_install.platform, "machine", lambda: "aarch64")
    assert ollama_install.asset()[0] == "ollama-linux-arm64.tar.zst"
    monkeypatch.setattr(ollama_install.platform, "machine", lambda: "x86_64")
    assert ollama_install.asset()[0] == "ollama-linux-amd64.tar.zst"
    monkeypatch.setattr(ollama_install.platform, "machine", lambda: "riscv64")
    assert ollama_install.plan()["supported"] is False


def test_an_app_only_mac_install_counts_as_installed(tmp_path, monkeypatch):
    monkeypatch.setattr(ollama_install.sys, "platform", "darwin")
    monkeypatch.setattr(ollama_install, "_home", lambda: tmp_path)
    monkeypatch.setattr(ollama_install.shutil, "which", lambda name: None)
    monkeypatch.setattr(ollama_install.Path, "is_dir", lambda self: str(self).startswith(str(tmp_path)) and Path.exists(self))
    assert not ollama_install.installed()
    (tmp_path / "Applications" / "Ollama.app" / "Contents" / "Resources").mkdir(parents=True)
    assert ollama_install.installed()  # opened at least once isn't needed: the app is there
    (tmp_path / "Applications/Ollama.app/Contents/Resources/ollama").write_text("")
    assert ollama_install.find().endswith("Ollama.app/Contents/Resources/ollama")  # a GUI app's short PATH misses it


def test_start_runs_the_server_and_waits_for_it(tmp_path, monkeypatch):
    monkeypatch.setattr(ollama_install.sys, "platform", "linux")
    monkeypatch.setattr(ollama_install, "mac_app", lambda: None)
    monkeypatch.setattr(ollama_install, "find", lambda: "/x/ollama")
    answers = iter([False, False, True])
    monkeypatch.setattr("localforge.backends.ollama.OllamaBackend.is_running", lambda self: next(answers))
    monkeypatch.setattr(ollama_install.time, "sleep", lambda s: None)
    started = []
    monkeypatch.setattr(ollama_install.subprocess, "Popen", lambda cmd, **k: started.append(cmd))
    ollama_install.start()
    assert started == [["/x/ollama", "serve"]]


def test_install_downloads_installs_then_starts(monkeypatch):
    monkeypatch.setattr(ollama_install.sys, "platform", "linux")
    monkeypatch.setattr(ollama_install.os, "name", "posix")
    monkeypatch.setattr(ollama_install.platform, "machine", lambda: "x86_64")
    order = []
    monkeypatch.setattr(ollama_install, "download", lambda name, dest, cb: order.append(("download", name)))
    monkeypatch.setattr(ollama_install, "_install_linux", lambda archive: (order.append(("install", archive.name)), Path("/h/.local/ollama/bin/ollama"))[1])
    monkeypatch.setattr(ollama_install, "start", lambda cb=None: order.append(("start",)))
    msg = ollama_install.install(lambda p: None)
    assert order == [("download", "ollama-linux-amd64.tar.zst"), ("install", "ollama-linux-amd64.tar.zst"), ("start",)]
    assert "started" in msg


def test_a_failed_download_installs_nothing(monkeypatch):
    monkeypatch.setattr(ollama_install.sys, "platform", "linux")
    monkeypatch.setattr(ollama_install.os, "name", "posix")
    monkeypatch.setattr(ollama_install.platform, "machine", lambda: "x86_64")

    def bad(*a):
        raise ollama_install.InstallError("checksum mismatch")

    monkeypatch.setattr(ollama_install, "download", bad)
    monkeypatch.setattr(ollama_install, "_install_linux", lambda a: pytest.fail("installed after a failed download"))
    monkeypatch.setattr(ollama_install, "start", lambda cb=None: pytest.fail("started after a failed download"))
    with pytest.raises(ollama_install.InstallError):
        ollama_install.install(lambda p: None)


def _server(tmp_path):
    out = io.StringIO()
    (tmp_path / "scratch").mkdir(exist_ok=True)
    trust.trust(tmp_path)
    server = StdioServer(tmp_path, "claude-opus-5", None, out=out, run_fn=lambda *a, **k: None,
                         scratch_root=tmp_path / "scratch", conversation=Conversation())
    return server, out


def _events(out, kind):
    return [e for e in (json.loads(l) for l in out.getvalue().splitlines() if l.strip()) if e["type"] == kind]


def test_the_app_reports_progress_and_the_outcome(tmp_path, monkeypatch):
    server, out = _server(tmp_path)
    monkeypatch.setattr(ollama_install, "installed", lambda: False)

    def fake_install(cb):
        cb({"state": "downloading", "completed": 5, "total": 10})
        cb({"state": "verifying"})
        cb({"state": "installing"})
        return "Installed Ollama in /Applications and started it."

    monkeypatch.setattr(ollama_install, "install", fake_install)
    server._install_ollama()
    states = [e["state"] for e in _events(out, "ollama_install")]
    assert states == ["downloading", "verifying", "installing", "done"]
    result = _events(out, "setup_result")[-1]
    assert result["ok"] and "Installed Ollama" in result["message"]
    assert _events(out, "setup_status") and _events(out, "setup_checks")  # the screens refresh


def test_the_app_says_why_an_install_failed(tmp_path, monkeypatch):
    server, out = _server(tmp_path)
    monkeypatch.setattr(ollama_install, "installed", lambda: False)

    def fail(cb):
        raise ollama_install.InstallError("The download didn't match Ollama's published checksum, so it was thrown away and nothing was installed. Try again.")

    monkeypatch.setattr(ollama_install, "install", fail)
    server._install_ollama()
    assert _events(out, "ollama_install")[-1]["state"] == "failed"
    result = _events(out, "setup_result")[-1]
    assert not result["ok"] and "checksum" in result["message"]


def test_already_installed_is_only_started(tmp_path, monkeypatch):
    server, out = _server(tmp_path)
    monkeypatch.setattr(ollama_install, "installed", lambda: True)
    monkeypatch.setattr(ollama_install, "install", lambda cb: pytest.fail("reinstalled"))
    started = []
    monkeypatch.setattr(ollama_install, "start", lambda cb=None: started.append(1))
    server._install_ollama()
    assert started and _events(out, "setup_result")[-1]["ok"]


def test_the_message_types_are_routed(tmp_path, monkeypatch):
    server, out = _server(tmp_path)
    calls = []
    monkeypatch.setattr(server, "_install_ollama", lambda: calls.append("install"))
    monkeypatch.setattr(server, "_start_ollama", lambda: calls.append("start"))
    server.handle({"type": "install_ollama"})
    server.handle({"type": "start_ollama"})
    import time
    for _ in range(50):
        if len(calls) == 2:
            break
        time.sleep(0.02)
    assert sorted(calls) == ["install", "start"]


def test_setup_status_says_what_install_would_fetch(tmp_path, monkeypatch):
    from localforge import serve as serve_module
    monkeypatch.setattr(serve_module.OllamaBackend, "is_running", lambda self: False)
    monkeypatch.setattr(ollama_install, "installed", lambda: False)
    monkeypatch.setattr(serve_module.shutil, "which", lambda name: None)
    st = serve_module._setup_status("claude-opus-5", None)
    assert st["ollama"]["installed"] is False
    assert st["ollama"]["install"]["source"].startswith("https://github.com/ollama/ollama/releases/latest")


def test_terminal_setup_offers_the_install_and_does_nothing_when_declined(monkeypatch):
    from localforge import cli as cli_module
    monkeypatch.setattr(cli_module.shutil, "which", lambda name: None)
    monkeypatch.setattr(ollama_install, "installed", lambda: False)
    monkeypatch.setattr(ollama_install, "install", lambda cb: pytest.fail("installed without a yes"))
    result = CliRunner().invoke(cli_module.app, ["setup"], input="n\n")
    assert result.exit_code == 1
    assert "official GitHub release" in result.output and "ollama.com/download" in result.output
