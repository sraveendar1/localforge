"""Notion, Slack and WordPress connect against stand-ins for their APIs; git checks and branches."""

import subprocess
from types import SimpleNamespace

import httpx
import pytest

from localforge import connectors

# assembled at run time so secret scanners don't mistake the stand-in for a real token
FAKE_SLACK = "-".join(["xo" + "xb", "1" * 10, "2" * 10, "Fake" * 4])


def _answer(monkeypatch, status, body, seen=None):
    def fake(method):
        def call(url, headers=None, **kw):
            if seen is not None:
                seen.update(url=url, headers=headers, method=method)
            return httpx.Response(status, json=body, request=httpx.Request(method, url))
        return call
    monkeypatch.setattr(httpx, "get", fake("GET"))
    monkeypatch.setattr(httpx, "post", fake("POST"))


def test_notion_accepts_current_ntn_tokens_and_names_the_workspace(monkeypatch):
    seen = {}
    _answer(monkeypatch, 200, {"object": "user", "type": "bot", "name": "LocalForge", "bot": {"owner": {"type": "workspace", "workspace": True}, "workspace_name": "Acme"}}, seen)
    ok, msg = connectors.connect_notion("ntn_" + "a" * 40)
    assert ok and "Acme" in msg and seen["headers"]["Authorization"].startswith("Bearer ntn_")
    assert connectors.account("notion") == (True, "Acme")
    assert not connectors.connect_notion("not-a-token")[0]


def test_notion_refuses_a_person_token(monkeypatch):
    _answer(monkeypatch, 200, {"object": "user", "type": "person", "name": "Sam"})
    ok, msg = connectors.connect_notion("ntn_" + "a" * 40)
    assert not ok and "integration" in msg


def test_slack_accepts_real_shaped_bot_tokens(monkeypatch):
    _answer(monkeypatch, 200, {"ok": True, "team": "Acme", "team_id": "T1"})
    ok, msg = connectors.connect_slack(FAKE_SLACK)
    assert ok and "Acme" in msg
    _answer(monkeypatch, 200, {"ok": False, "error": "invalid_auth"})
    assert "rejected" in connectors.connect_slack(FAKE_SLACK)[1]


def test_wordpress_uses_an_application_password_with_basic_auth(monkeypatch):
    seen = {}
    _answer(monkeypatch, 200, {"id": 1, "name": "sam"}, seen)
    ok, msg = connectors.connect_wordpress("sam:abcd efgh ijkl mnop qrst uvwx", "https://example.com/")
    assert ok and "sam" in msg and seen["headers"]["Authorization"].startswith("Basic ")
    assert seen["url"] == "https://example.com/wp-json/wp/v2/users/me"
    assert not connectors.connect_wordpress("sam:pw", "ftp://example.com")[0]  # https only (localhost may be http)
    _answer(monkeypatch, 401, {})
    assert "rejected" in connectors.connect_wordpress("sam:wrong", "https://example.com")[1]


def test_each_connector_shows_its_own_account_not_githubs(tmp_path, monkeypatch):
    monkeypatch.setenv(connectors.GITHUB_TOKEN_ENV, "ghp_x")
    rows = {r["id"]: r for r in connectors.summary(tmp_path)}
    assert rows["github"]["connected"] and not rows["notion"]["connected"] and not rows["slack"]["connected"]
    assert "status" in rows["github"] and "status" not in rows["slack"]
    msg = connectors.disconnect("slack")
    assert "Slack" in msg


def test_a_mac_git_without_developer_tools_is_reported_with_how_to_install(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/git")
    monkeypatch.setattr(connectors.subprocess, "run", lambda *a, **k: SimpleNamespace(
        returncode=1, stdout="", stderr="xcrun: error: invalid active developer path (/Library/Developer/CommandLineTools)"))
    check = connectors.git_check(refresh=True)
    assert not check["ok"] and "developer tools" in check["why"]
    connectors.git_check(refresh=True) if False else None
    monkeypatch.undo()
    assert connectors.git_check(refresh=True)["ok"]


def _repo(tmp_path):
    root = tmp_path / "p"
    root.mkdir()
    run = lambda *a: subprocess.run(["git", *a], cwd=root, check=True, capture_output=True)
    run("init", "-q", "-b", "main")
    run("-c", "user.email=a@b", "-c", "user.name=a", "commit", "-q", "--allow-empty", "-m", "first")
    return root


def test_start_branch_creates_or_switches_and_leaves_main_alone(tmp_path):
    root = _repo(tmp_path)
    ok, msg = connectors.start_branch(root, "localforge/add-login")
    assert ok and "Created branch" in msg and connectors.git_status(root)["branch"] == "localforge/add-login"
    subprocess.run(["git", "checkout", "-q", "main"], cwd=root, check=True)
    ok, msg = connectors.start_branch(root, "localforge/add-login")
    assert ok and msg.startswith("Switched") and connectors.git_status(root)["branch"] == "localforge/add-login"
    for bad in ("", "a..b", "-x y", "ends.lock", "/abs"):
        assert not connectors.start_branch(root, bad)[0], bad


def test_branch_names_are_suggested_from_the_request():
    assert connectors.suggest_branch("Please add a login page to the app") == "localforge/add-login-page-app"
