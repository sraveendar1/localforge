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


def test_relogin_runs_the_cli_login_then_checks_it(monkeypatch):
    s = _server()
    calls = []
    monkeypatch.setattr(cli_transport, "available", lambda p: True)
    monkeypatch.setattr(cli_transport, "probe", lambda p: (True, ""))
    monkeypatch.setattr(subprocess, "run", lambda cmd, **k: calls.append(cmd) or types.SimpleNamespace(returncode=0, stdout="", stderr=""))
    s._relogin("anthropic")
    assert calls == [["claude", "auth", "login"]]
    assert ("signin_needed", {"provider": ""}) in s.events
    assert s.events[-1][0] == "setup_result" and s.events[-1][1]["ok"]


def test_relogin_reports_a_failed_or_unanswering_login(monkeypatch):
    s = _server()
    monkeypatch.setattr(cli_transport, "available", lambda p: True)
    monkeypatch.setattr(subprocess, "run", lambda cmd, **k: types.SimpleNamespace(returncode=1, stdout="", stderr="cancelled"))
    s._relogin("anthropic")
    assert s.events[-1][1]["ok"] is False and "cancelled" in s.events[-1][1]["message"]
