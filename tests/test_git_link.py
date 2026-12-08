"""Linking a folder to a repository that already exists on GitHub, then pulling (asked for: "link a
new folder to a Git repo if the repo exists... sync it locally, meaning push and pull"). A local bare
repository whose path contains "github.com" stands in for GitHub; the GitHub API answer is a stand-in."""

import subprocess
import types

import pytest

from localforge import connectors


def git(root, *args):
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout


@pytest.fixture
def github(tmp_path, monkeypatch):
    """A repository on "GitHub" with one commit on main, and someone else's clone to push from."""
    remote = tmp_path / "github.com" / "me" / "proj.git"
    remote.mkdir(parents=True)
    git(remote, "init", "--bare", "-q", "-b", "main")
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(remote), str(other))
    for r in (other,):
        git(r, "config", "user.email", "o@example.com")
        git(r, "config", "user.name", "O")
    (other / "app.py").write_text("print('hi')\n")
    git(other, "add", "-A")
    git(other, "commit", "-qm", "first")
    git(other, "push", "-q", "origin", "HEAD:main")
    monkeypatch.setenv(connectors.GITHUB_TOKEN_ENV, "ghp_" + "x" * 36)
    monkeypatch.setattr(connectors, "_resolve_repo", lambda name, token: ((str(remote), "main", False), "") if name == "me/proj" else (None, "me/missing wasn't found"))
    monkeypatch.setenv("GIT_AUTHOR_NAME", "T"); monkeypatch.setenv("GIT_AUTHOR_EMAIL", "t@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "T"); monkeypatch.setenv("GIT_COMMITTER_EMAIL", "t@example.com")
    return remote, other


def test_names_and_addresses_are_understood():
    for text in ("me/proj", "https://github.com/me/proj", "https://github.com/me/proj.git", "git@github.com:me/proj.git"):
        assert connectors.parse_repo(text) == "me/proj", text
    assert connectors.parse_repo("not a repo") is None


def test_a_new_folder_is_linked_and_gets_the_files(github, tmp_path):
    folder = tmp_path / "new"
    folder.mkdir()
    (folder / "notes.md").write_text("mine\n")  # something already here stays
    ok, text = connectors.link_repo(folder, "https://github.com/me/proj")
    assert ok, text
    assert (folder / "app.py").read_text() == "print('hi')\n"
    assert (folder / "notes.md").exists() and "1 file" in text
    assert connectors.git_status(folder)["branch"] == "main"
    assert connectors.enabled(folder, "github")


def test_a_file_on_both_sides_stops_it_before_anything_is_overwritten(github, tmp_path):
    folder = tmp_path / "clash"
    folder.mkdir()
    (folder / "app.py").write_text("mine\n")
    ok, text = connectors.link_repo(folder, "me/proj")
    assert not ok and "app.py" in text and "Nothing was changed" in text
    assert (folder / "app.py").read_text() == "mine\n"
    assert not git(folder, "remote")  # not left half-linked


def test_an_unknown_repository_changes_nothing(github, tmp_path):
    folder = tmp_path / "x"
    folder.mkdir()
    ok, text = connectors.link_repo(folder, "me/missing")
    assert not ok and not (folder / ".git").exists()


def test_pull_fast_forwards_and_reports_what_came_down(github, tmp_path):
    remote, other = github
    folder = tmp_path / "new"
    folder.mkdir()
    assert connectors.link_repo(folder, "me/proj")[0]
    (other / "lib.py").write_text("x = 1\n")
    git(other, "add", "-A"); git(other, "commit", "-qm", "second"); git(other, "push", "-q", "origin", "HEAD:main")
    result = connectors.pull(folder)
    assert result["ok"] and "1 new commit" in result["message"], result
    assert (folder / "lib.py").exists()
    assert connectors.pull(folder)["message"].endswith("already up to date with GitHub.")


def test_pull_with_changes_on_both_sides_asks_then_merges_or_names_the_conflicts(github, tmp_path):
    remote, other = github
    folder = tmp_path / "new"
    folder.mkdir()
    assert connectors.link_repo(folder, "me/proj")[0]
    (folder / "mine.py").write_text("a = 1\n"); git(folder, "add", "-A"); git(folder, "commit", "-qm", "mine")
    (other / "theirs.py").write_text("b = 2\n"); git(other, "add", "-A"); git(other, "commit", "-qm", "theirs"); git(other, "push", "-q", "origin", "HEAD:main")
    first = connectors.pull(folder)
    assert not first["ok"] and first.get("needs_merge")
    merged = connectors.pull(folder, merge=True)
    assert merged["ok"] and (folder / "theirs.py").exists() and (folder / "mine.py").exists()

    # a real conflict: undone, files named, nothing half-merged
    (folder / "app.py").write_text("mine\n"); git(folder, "commit", "-qam", "edit mine")
    git(other, "pull", "-q", "--no-rebase", "origin", "main")
    (other / "app.py").write_text("theirs\n"); git(other, "commit", "-qam", "edit theirs"); git(other, "push", "-q", "origin", "HEAD:main")
    clash = connectors.pull(folder, merge=True)
    assert not clash["ok"] and clash["conflicts"] == ["app.py"]
    assert (folder / "app.py").read_text() == "mine\n" and "MERGE_HEAD" not in git(folder, "status")


def test_the_app_links_and_pulls_and_says_what_happened(github, tmp_path):
    import io, json
    from localforge import serve, trust
    from localforge.orchestrator import Conversation

    folder = tmp_path / "app"
    folder.mkdir()
    trust.trust(folder)
    (tmp_path / "s").mkdir()
    out = io.StringIO()
    server = serve.StdioServer(folder, "", None, out=out, run_fn=lambda *a, **k: None, scratch_root=tmp_path / "s", conversation=Conversation())
    server._link_repo("me/proj")
    server._git_pull()
    events = [json.loads(l) for l in out.getvalue().splitlines() if l.strip()]
    results = [e for e in events if e["type"] == "connector_result"]
    assert results[0]["ok"] and "Linked to me/proj" in results[0]["message"]
    assert results[1]["ok"] and "already up to date" in results[1]["message"]
