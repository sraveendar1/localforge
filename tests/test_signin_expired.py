import subprocess
import types

from localforge import cli_transport, serve

EXPIRED = cli_transport.CLINotAvailableError("claude exited 1: Failed to authenticate: OAuth session expired and could not be refreshed")


def _server():
    s = serve.StdioServer.__new__(serve.StdioServer)
    s.events = []
    s.emit = lambda t, **k: s.events.append((t, k))
    s._emit_setup_status = lambda: None
    s._setup_result = lambda ok, message: s.events.append(("setup_result", {"ok": ok, "message": message}))
    return s


def test_an_expired_login_is_recognised_and_explained():
    assert serve._signin_expired(EXPIRED, "anthropic")
    msg, needs_setup = serve._friendly_failure(EXPIRED, "claude-sonnet-5", "anthropic")
    assert "sign-in has expired" in msg and "Sign in again" in msg and not needs_setup


def test_a_usage_limit_or_an_api_key_route_is_not_a_signin_problem():
    limit = cli_transport.CLINotAvailableError("claude exited 1: You've hit your session limit · resets 11:40am")
    assert not serve._signin_expired(limit, "anthropic")
    assert not serve._signin_expired(EXPIRED, None)


def _fake_claude(tmp_path, monkeypatch, body: str):
    """A stand-in `claude` on the PATH: the sign-in runs it as a real process (streamed output)."""
    import os
    import stat
    exe = tmp_path / "claude"
    exe.write_text("#!/bin/sh\necho \"$@\" > " + str(tmp_path / "args") + "\n" + body)
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")


def test_relogin_runs_the_cli_login_then_checks_it(monkeypatch, tmp_path):
    s = _server()
    _fake_claude(tmp_path, monkeypatch, "echo 'Login successful.'\nexit 0\n")
    monkeypatch.setattr(cli_transport, "available", lambda p: True)
    monkeypatch.setattr(cli_transport, "probe", lambda p: (True, ""))
    assert s._relogin("anthropic") is True
    assert (tmp_path / "args").read_text().strip() == "auth login"
    assert ("signin_needed", {"provider": ""}) in s.events
    assert s.events[-1][0] == "setup_result" and s.events[-1][1]["ok"]


def test_relogin_reports_a_failed_or_unanswering_login(monkeypatch, tmp_path):
    s = _server()
    _fake_claude(tmp_path, monkeypatch, "echo cancelled\nexit 1\n")
    monkeypatch.setattr(cli_transport, "available", lambda p: True)
    assert s._relogin("anthropic") is False
    assert s.events[-1][1]["ok"] is False and "cancelled" in s.events[-1][1]["message"]


def _steps(monkeypatch, model="claude-sonnet-5", cli="anthropic", **patch):
    import socket
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: types.SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(cli_transport, "available", lambda p: patch.get("available", True))
    monkeypatch.setattr(cli_transport, "probe", lambda p: patch.get("probe", (True, "")))
    return {s["id"]: s for s in serve._session_check(model, cli)}


def test_the_walkthrough_passes_when_everything_works(monkeypatch):
    steps = _steps(monkeypatch)
    assert all(s["state"] == "ok" for s in steps.values()) and "login" in steps


def test_the_walkthrough_points_an_expired_login_at_sign_in(monkeypatch):
    steps = _steps(monkeypatch, probe=(False, "Failed to authenticate: OAuth session expired"))
    assert steps["login"]["state"] == "fail" and steps["login"]["fix"] == "signin"


def test_the_walkthrough_treats_a_usage_limit_as_a_warning_not_a_signin(monkeypatch):
    steps = _steps(monkeypatch, probe=(False, "You've hit your session limit · resets 11:40am"))
    assert steps["login"]["state"] == "warn" and steps["login"]["fix"] == "switch"


def test_the_walkthrough_stops_at_a_missing_cli(monkeypatch):
    steps = _steps(monkeypatch, available=False)
    assert steps["cli"]["fix"] == "install" and "login" not in steps


def test_the_walkthrough_asks_for_a_missing_api_key(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    steps = _steps(monkeypatch, cli=None)
    assert steps["key"]["state"] == "fail" and steps["key"]["fix"] == "keys"
