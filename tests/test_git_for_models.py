"""A `git push` the model runs works like the Connectors card's (credentials supplied, never git config)."""

import subprocess

import pytest

from localforge import config, connectors
from localforge.workspace import Workspace, WorkspaceError


def _repo(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    return root


def _ws(root):
    return Workspace(root, approver=lambda *a: True)


def test_global_git_settings_are_refused(tmp_path):
    ws = _ws(_repo(tmp_path))
    for cmd in ("git config --global credential.helper osxkeychain",
                "cd x && git config --global user.name 'someone'",
                "git config credential.helper store"):
        with pytest.raises(WorkspaceError, match="global or credential"):
            ws.run_command(cmd)
    assert ws.run_command("git config user.name tester && git config user.name").endswith("tester")  # local config is fine


def test_the_token_reaches_a_git_network_command_only_when_github_is_on_for_the_project(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    monkeypatch.setenv(connectors.GITHUB_TOKEN_ENV, "ghp_secret123")
    assert "GIT_CONFIG_COUNT" not in connectors.git_env(root, "git push origin main")  # not switched on yet
    connectors.set_project(root, "github", enabled=True)
    env = connectors.git_env(root, "git push origin main")
    assert env["GIT_TERMINAL_PROMPT"] == "0" and env["GIT_CONFIG_COUNT"] == "4"
    assert "extraheader" in env["GIT_CONFIG_KEY_0"] and env["GIT_CONFIG_VALUE_1"] == ""
    assert "GIT_CONFIG_COUNT" not in connectors.git_env(root, "git status")  # no network, no token


def test_a_real_push_authenticates_and_the_token_never_reaches_the_model(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    monkeypatch.setenv(connectors.GITHUB_TOKEN_ENV, "ghp_secret123")
    connectors.set_project(root, "github", enabled=True)
    seen = tmp_path / "seen.txt"
    # a stand-in `git` that records the settings it was given, as a pushed command would receive them
    shim = tmp_path / "bin"
    shim.mkdir()
    (shim / "git").write_text(f"#!/bin/sh\nenv | grep GIT_CONFIG_VALUE_0 > {seen}\necho \"$GIT_CONFIG_VALUE_0\"\nexit 1\n")
    (shim / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim}:/usr/bin:/bin")
    result = _ws(root).run_command("git push origin main")
    assert "ghp_secret123" in seen.read_text() or "AUTHORIZATION: basic" in seen.read_text()  # git got it
    import base64

    encoded = base64.b64encode(b"x-access-token:ghp_secret123").decode()
    assert encoded not in result and "ghp_secret123" not in result  # the model didn't
    assert "***" in result


def test_a_failed_push_says_what_is_wrong_and_what_not_to_do(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    monkeypatch.delenv(connectors.GITHUB_TOKEN_ENV, raising=False)
    hint = connectors.failed_git_hint(root, "git push origin x", "fatal: could not read Username for 'https://github.com'")
    assert "isn't connected" in hint and "do not run `git config`" in hint
    monkeypatch.setenv(connectors.GITHUB_TOKEN_ENV, "t")
    connectors.set_project(root, "github", enabled=True)
    assert "token" in connectors.failed_git_hint(root, "git push", "remote: Permission denied (403)").lower()
    assert connectors.failed_git_hint(root, "git push", "something unrelated") == ""


def test_commit_author_comes_from_the_connected_account_when_git_has_none(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv(connectors.GITHUB_TOKEN_ENV, "t")
    monkeypatch.setenv("LOCALFORGE_GITHUB_LOGIN", "octo")
    monkeypatch.setattr(connectors, "_github", lambda *a, **k: (_ for _ in ()).throw(OSError("offline")))
    env = connectors.git_env(root, "git commit -m x")
    assert env["GIT_AUTHOR_EMAIL"] == "octo@users.noreply.github.com" and env["GIT_COMMITTER_NAME"] == "octo"
    subprocess.run(["git", "config", "user.name", "Real Person"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "real@person.dev"], cwd=root, check=True)
    assert "GIT_AUTHOR_EMAIL" not in connectors.git_env(root, "git commit -m x")  # a real identity is kept
    assert "GIT_AUTHOR_EMAIL" not in connectors.git_env(root, "git status")
