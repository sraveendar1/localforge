"""The web sign-in (`claude auth login`) from the desktop app: the link it prints reaches the app,
a pasted code reaches the CLI, a signed-out "Use my login" signs in first, and failures say why.
A stand-in `claude` script plays the CLI (it prints what the real one printed when run here)."""
import io
import json
import os
import stat
import threading
import time

import pytest

from localforge import cli_transport, config, trust
from localforge.orchestrator import Conversation
from localforge.serve import StdioServer

URL = "https://claude.ai/oauth/authorize?code=true&client_id=abc&state=xyz"

SCRIPT = f"""#!/bin/sh
printf 'Opening browser to sign in…\\nIf the browser didn'"'"'t open, visit:\\n{URL}\\nPaste code here if prompted > '
read code
if [ "$code" = "good-code" ]; then echo "Login successful."; exit 0; fi
echo "Invalid code"; exit 1
"""


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    exe = bin_dir / "claude"
    exe.write_text(SCRIPT)
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(cli_transport, "probe", lambda provider: (True, ""))
    return exe


def _server(tmp_path):
    out = io.StringIO()
    (tmp_path / "scratch").mkdir(exist_ok=True)
    trust.trust(tmp_path)
    server = StdioServer(tmp_path, "", None, out=out, run_fn=lambda *a, **k: None, scratch_root=tmp_path / "scratch", conversation=Conversation())
    return server, out


def _events(out, kind):
    return [e for e in (json.loads(l) for l in out.getvalue().splitlines() if l.strip()) if e["type"] == kind]


def _wait_for(pred, seconds=10):
    end = time.time() + seconds
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


def test_the_link_reaches_the_app_and_a_pasted_code_finishes_the_sign_in(tmp_path, fake_claude):
    server, out = _server(tmp_path)
    done = threading.Thread(target=server._relogin, args=("anthropic",))
    done.start()
    assert _wait_for(lambda: any(e["url"] for e in _events(out, "signin_link")))
    link = next(e for e in _events(out, "signin_link") if e["url"])
    assert link["url"] == URL and link["provider"] == "anthropic" and link["code_prompt"]
    server.handle({"type": "signin_code", "code": "good-code"})
    done.join(10)
    assert not done.is_alive()
    assert _events(out, "signin_link")[-1]["url"] == ""  # the card closes
    result = _events(out, "setup_result")[-1]
    assert result["ok"] and "Signed in" in result["message"]


def test_a_wrong_code_says_the_sign_in_didnt_finish(tmp_path, fake_claude):
    server, out = _server(tmp_path)
    done = threading.Thread(target=server._relogin, args=("anthropic",))
    done.start()
    assert _wait_for(lambda: any(e["url"] for e in _events(out, "signin_link")))
    server._signin_code("bad-code")
    done.join(10)
    result = _events(out, "setup_result")[-1]
    assert not result["ok"] and "Invalid code" in result["message"]


def test_use_my_login_when_signed_out_signs_in_first_then_saves(tmp_path, fake_claude, monkeypatch):
    server, out = _server(tmp_path)
    answers = iter([(False, "Not logged in · Please run /login"), (True, "")])
    monkeypatch.setattr(cli_transport, "probe", lambda provider: next(answers))
    saved = []
    monkeypatch.setattr(server, "_make_default_orchestrator", lambda model, auth: saved.append((model, auth)))
    done = threading.Thread(target=server._use_login, args=("anthropic",))
    done.start()
    assert _wait_for(lambda: any(e["url"] for e in _events(out, "signin_link")))
    server._signin_code("good-code")
    done.join(10)
    assert saved and saved[0][1][config.AUTH_METHOD_ENV_VAR] == config.AUTH_CLI_LOGIN
    assert _events(out, "setup_result")[-1]["ok"]


def test_a_code_with_a_newline_or_no_sign_in_running_is_ignored(tmp_path):
    server, out = _server(tmp_path)
    server._signin_code("abc")  # nothing running: nothing happens, nothing raises
    server._login_proc = type("P", (), {"poll": lambda self: None, "stdin": None})()
    server._signin_code("a\nb")  # would be two answers to the CLI
