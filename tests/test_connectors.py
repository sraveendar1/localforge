import subprocess

import pytest

from localforge import config, connectors, serve


def git(root, *args):
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout


@pytest.fixture
def repo(tmp_path, monkeypatch):
    # A bare repository whose path contains "github.com" stands in for GitHub.
    remote = tmp_path / "github.com" / "me" / "proj.git"
    remote.mkdir(parents=True)
    git(remote, "init", "--bare", "-q")
    root = tmp_path / "proj"
    root.mkdir()
    git(root, "init", "-q", "-b", "feature")
    git(root, "config", "user.email", "t@example.com")
    git(root, "config", "user.name", "T")
    git(root, "remote", "add", "origin", str(remote))
    (root / "a.txt").write_text("one\n")
    monkeypatch.setenv(connectors.GITHUB_TOKEN_ENV, "ghp_" + "x" * 36)
    return root, remote


def test_connectors_are_off_per_project_until_switched_on(tmp_path):
    assert not connectors.enabled(tmp_path, "github")
    connectors.set_project(tmp_path, "github", enabled=True, auto_upload=True)
    assert connectors.enabled(tmp_path, "github") and connectors.auto_upload(tmp_path)
    connectors.set_project(tmp_path, "github", enabled=False)
    assert not connectors.auto_upload(tmp_path)  # off means nothing runs automatically
    assert (tmp_path / ".localforge" / "connectors.json").exists()


def test_upload_commits_and_pushes_the_current_branch(repo):
    root, remote = repo
    ok, text = connectors.upload(root, "Add a.txt")
    assert ok and "Pushed `feature`" in text
    assert "Add a.txt" in git(remote, "log", "--oneline", "feature")
    ok, text = connectors.upload(root, "again")
    assert ok and "Nothing to upload" in text


def test_main_is_never_pushed_without_an_explicit_ok(repo):
    root, remote = repo
    git(root, "checkout", "-q", "-b", "main")
    ok, text = connectors.upload(root, "x")
    assert not ok and "main" in text
    assert git(root, "status", "--porcelain")  # nothing was committed either
    assert connectors.preview(root)["protected"]
    assert connectors.upload(root, "x", allow_protected=True)[0]
    assert "x" in git(remote, "log", "--oneline", "main")


def test_upload_explains_what_is_missing(tmp_path, monkeypatch):
    monkeypatch.delenv(connectors.GITHUB_TOKEN_ENV, raising=False)
    assert "isn't connected" in connectors.upload(tmp_path, "x")[1]
    monkeypatch.setenv(connectors.GITHUB_TOKEN_ENV, "ghp_" + "x" * 36)
    assert "isn't a git repository" in connectors.upload(tmp_path, "x")[1]
    git(tmp_path, "init", "-q")
    assert "no `origin`" in connectors.upload(tmp_path, "x")[1]
    git(tmp_path, "remote", "add", "origin", "https://gitlab.com/me/x.git")
    assert "isn't a GitHub repository" in connectors.upload(tmp_path, "x")[1]


def test_the_token_never_shows_in_messages():
    token = "ghp_" + "s" * 36
    assert token not in connectors._clean(f"fatal: https://u:{token}@github.com/x denied {token}", token)


def test_connecting_checks_the_token_with_github_first(monkeypatch):
    saved = {}
    monkeypatch.setattr(config, "save", lambda values: saved.update(values))
    assert not connectors.connect_github("not a token")[0] and not saved
    monkeypatch.setattr(connectors, "verify_github", lambda t: (None, "GitHub rejected that token"))
    assert "rejected" in connectors.connect_github("ghp_" + "a" * 36)[1] and not saved
    monkeypatch.setattr(connectors, "verify_github", lambda t: ("octocat", ""))
    ok, text = connectors.connect_github("ghp_" + "a" * 36)
    assert ok and "octocat" in text and saved["LOCALFORGE_GITHUB_LOGIN"] == "octocat"


def _server(root, monkeypatch):
    s = serve.StdioServer.__new__(serve.StdioServer)
    s.root, s.events = root, []
    s.emit = lambda t, **k: s.events.append((t, k))
    import threading
    s._upload_lock = threading.Lock()
    s._pending_push, s._push_seq = None, 0
    monkeypatch.setattr(serve.StdioServer, "busy", property(lambda self: False))
    return s


def _wait_for(s, kind):
    import time
    for _ in range(100):
        found = [k for t, k in s.events if t == kind]
        if found:
            return found[-1]
        time.sleep(0.05)
    raise AssertionError(f"no {kind}: {s.events}")


def _proposal(s):
    return [k for t, k in s.events if t == "push_proposal"][-1]


def test_a_push_is_only_proposed_until_the_user_confirms_it(repo, monkeypatch):
    root, remote = repo
    s = _server(root, monkeypatch)
    connectors.set_project(root, "github", enabled=True)
    s._connector_upload("Add a.txt", False)
    p = _proposal(s)
    assert p["branch"] == "feature" and p["file_count"] == 1 and "a.txt" in p["files"][0] and not p["protected"]
    assert "fingerprint" not in p
    assert not git(remote, "branch")  # nothing was pushed yet
    s._push_confirm(p["id"], "Add a.txt", False)
    assert _wait_for(s, "connector_result")["ok"]
    assert "Add a.txt" in git(remote, "log", "--oneline", "feature")


def test_a_stale_or_changed_proposal_pushes_nothing(repo, monkeypatch):
    root, remote = repo
    s = _server(root, monkeypatch)
    connectors.set_project(root, "github", enabled=True)
    s._connector_upload("x", False)
    p = _proposal(s)
    (root / "b.txt").write_text("written after the review\n")
    s._push_confirm(p["id"], "x", False)
    assert "changed since you reviewed" in _wait_for(s, "connector_result")["message"]
    s._push_confirm(p["id"], "x", False)  # and the old id can't be reused
    assert "out of date" in [k for t, k in s.events if t == "connector_result"][-1]["message"]
    assert not git(remote, "branch")


def test_pushing_to_main_needs_the_second_confirmation(repo, monkeypatch):
    root, remote = repo
    git(root, "checkout", "-q", "-b", "main")
    s = _server(root, monkeypatch)
    connectors.set_project(root, "github", enabled=True)
    s._connector_upload("x", False)
    p = _proposal(s)
    assert p["protected"]
    s._push_confirm(p["id"], "x", False)
    assert "confirm that you mean to push to `main`" in _wait_for(s, "connector_result")["message"]
    assert not git(remote, "branch")
    s._push_confirm(p["id"], "x", True)
    assert [k for t, k in s.events if t == "connector_result"][-1]["ok"]
    assert "x" in git(remote, "log", "--oneline", "main")


def test_after_a_task_the_upload_is_offered_never_done(repo, monkeypatch):
    root, remote = repo
    s = _server(root, monkeypatch)
    s._maybe_auto_upload("Add a.txt", {"files": ["a.txt"]}, False)
    assert not any(t == "push_proposal" for t, _ in s.events)  # off by default
    connectors.set_project(root, "github", enabled=True, auto_upload=True)
    s._maybe_auto_upload("Add a.txt", {"files": []}, False)  # no file changes: nothing to offer
    assert not any(t == "push_proposal" for t, _ in s.events)
    s._maybe_auto_upload("Add a.txt", {"files": ["a.txt"]}, False)
    p = _proposal(s)
    assert p["automatic"] and p["message"] == "Add a.txt"
    assert not git(remote, "branch")


@pytest.mark.parametrize("text", [
    "commit and push", "Commit & push", "please commit and push my changes", "push to github",
    "push my changes to GitHub", "commit and push: fix the login page", "can you commit and push now?",
    'commit and push with message "Add signals"', "upload to github",
])
def test_chat_requests_to_commit_and_push_are_recognised(text):
    assert connectors.wants_upload(text)


@pytest.mark.parametrize("text", [
    "add a push notification when a signal fires", "upload the CSV to the dashboard",
    "commit to building the strategy page first", "write a script that pushes data to the API",
    "explain how push works in git",
])
def test_ordinary_tasks_are_not_mistaken_for_an_upload(text):
    assert not connectors.wants_upload(text)


def test_the_commit_message_is_taken_from_the_request():
    assert connectors.message_from('commit and push with message "Add signals"') == "Add signals"
    assert connectors.message_from("commit and push: fix the login page") == "fix the login page"
    assert connectors.message_from("commit and push") == ""


def test_typing_commit_and_push_brings_up_the_review_not_the_model(repo, monkeypatch):
    root, remote = repo
    s = _server(root, monkeypatch)
    s._begin_run = lambda *a, **k: pytest.fail("sent to the orchestrator")
    connectors.set_project(root, "github", enabled=True)
    s.handle_push_command("Add a.txt")
    p = _wait_for(s, "push_proposal")
    assert p["message"] == "Add a.txt"
    assert not git(remote, "branch")


def test_push_explains_setup_when_github_is_off(tmp_path, monkeypatch):
    s = _server(tmp_path, monkeypatch)
    monkeypatch.delenv(connectors.GITHUB_TOKEN_ENV, raising=False)
    s.handle_push_command("")
    assert "connect GitHub first" in s.events[-1][1]["text"]
    monkeypatch.setenv(connectors.GITHUB_TOKEN_ENV, "ghp_" + "x" * 36)
    s.handle_push_command("")
    assert "not switched on for this project" in s.events[-1][1]["text"]


def test_a_git_push_run_by_a_task_is_always_asked_even_with_auto_approve(repo, monkeypatch, tmp_path):
    from localforge.workspace import Workspace
    root, remote = repo
    git(root, "checkout", "-q", "-b", "main")
    s = serve.StdioServer.__new__(serve.StdioServer)
    s.events = []
    s.emit = lambda t, **k: s.events.append((t, k))
    s.auto_approve, s.always_allow = True, {"push", "command"}
    import threading
    s._cancel = threading.Event()
    s._pending_lock, s._pending, s._pending_info = threading.Lock(), {}, {}
    asked = []

    def approver(kind, title, detail):
        asked.append((kind, title))
        if kind == "push":  # the real approve() must not wave it through: answer "decline" for the user
            threading.Timer(0.1, lambda: [s.resolve_approval(i, "decline") if hasattr(s, "resolve_approval") else s._pending[i][1].__setitem__(0, "decline") or s._pending[i][0].set() for i in list(s._pending)]).start()
        return s.approve(kind, title, detail)

    ws = Workspace(root, approver=approver)
    out = ws.run_command("git push origin main")
    assert "declined" in out
    assert asked[0][0] == "push" and asked[0][1].startswith("⚠ Push to main")
    assert any(t == "approval_request" for t, _ in s.events) and not any(t == "approval_auto" for t, _ in s.events)
    assert ws.run_command("echo hello").strip().endswith("hello")  # ordinary commands still auto-approve


# --- classic tokens, certificates, SSH remotes ---------------------------------------------------

class _Resp:
    def __init__(self, status, body=None, headers=None):
        self.status_code, self._body, self.headers = status, body or {}, headers or {}

    def json(self):
        return self._body


def test_the_token_check_uses_httpx_not_pythons_own_client(monkeypatch):
    # The packaged Mac app's built-in client can't find the system certificates; httpx carries its own.
    import httpx
    seen = {}

    def get(url, headers, timeout, verify=True):
        seen.update(url=url, auth=headers["Authorization"], verify=verify)
        return _Resp(200, {"login": "octocat"}, {"x-oauth-scopes": "repo, workflow"})

    monkeypatch.setattr(httpx, "get", get)
    assert connectors.verify_github("ghp_" + "a" * 36) == ("octocat", "")
    assert seen["url"] == "https://api.github.com/user" and seen["auth"].startswith("Bearer ghp_")
    assert "urllib" not in open(connectors.__file__).read()
    import ssl
    assert isinstance(seen["verify"], ssl.SSLContext)  # the OS's own certificates (truststore)


def test_a_classic_token_without_repo_scope_is_refused_with_how_to_fix(monkeypatch):
    import httpx
    monkeypatch.setattr(httpx, "get", lambda *a, **k: _Resp(200, {"login": "octocat"}, {"x-oauth-scopes": "read:user, gist"}))
    login, why = connectors.verify_github("ghp_" + "a" * 36)
    assert login is None and "repo" in why and "Tokens (classic)" in why
    monkeypatch.setattr(httpx, "get", lambda *a, **k: _Resp(200, {"login": "octocat"}, {"x-oauth-scopes": "public_repo"}))
    assert connectors.verify_github("ghp_" + "a" * 36)[0] == "octocat"


def test_a_fine_grained_token_has_no_scope_header_and_is_accepted(monkeypatch):
    import httpx
    monkeypatch.setattr(httpx, "get", lambda *a, **k: _Resp(200, {"login": "octocat"}))
    assert connectors.verify_github("github_pat_" + "a" * 40)[0] == "octocat"


def test_network_and_rejection_errors_are_explained(monkeypatch):
    import httpx

    def boom(*a, **k):
        raise httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] unable to get local issuer certificate")

    monkeypatch.setattr(httpx, "get", boom)
    assert "replacing GitHub's certificate" in connectors.verify_github("ghp_" + "a" * 36)[1]

    def down(*a, **k):
        raise httpx.ConnectError("Name or service not known")

    monkeypatch.setattr(httpx, "get", down)
    assert "couldn't reach GitHub" in connectors.verify_github("ghp_" + "a" * 36)[1]
    monkeypatch.setattr(httpx, "get", lambda *a, **k: _Resp(401))
    assert "rejected" in connectors.verify_github("ghp_" + "a" * 36)[1]


@pytest.mark.parametrize("pasted", [
    "  ghp_" + "a" * 36 + "\n", '"ghp_' + "a" * 36 + '"', "token ghp_" + "a" * 36, "Bearer ghp_" + "a" * 36, "ghp_" + "a" * 18 + "\n" + "a" * 18,
])
def test_a_pasted_token_is_cleaned(pasted):
    assert connectors.clean_token(pasted) == "ghp_" + "a" * 36


def test_an_ssh_remote_is_pushed_over_https_with_the_token(repo, monkeypatch):
    root, _ = repo
    seen = []
    real = subprocess.run

    def run(cmd, **k):
        if "push" in cmd:
            seen.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return real(cmd, **k)

    git(root, "remote", "set-url", "origin", "git@github.com:me/proj.git")
    monkeypatch.setattr(connectors.subprocess, "run", run)
    ok, _ = connectors.upload(root, "x")
    cmd = " ".join(seen[0])
    assert ok and "url.https://github.com/.insteadOf=git@github.com:" in cmd and "credential.helper=" in cmd
    assert "extraheader=AUTHORIZATION: basic" in cmd


def test_a_refused_push_says_what_to_do():
    assert "Contents: Read and write" in connectors.push_hint("remote: Permission to me/x.git denied to octocat. 403")
    assert "Reconnect" in connectors.push_hint("fatal: Authentication failed for 'https://github.com/me/x.git/'")
    assert "pull them first" in connectors.push_hint("! [rejected] main -> main (fetch first)")
