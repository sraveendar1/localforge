"""Connectors: outside services a project can use from inside LocalForge. The first is GitHub, for
committing and pushing ("uploading") the project's changes.

- The GitHub token belongs to the account, so it is saved once with the other settings
  (`~/.config/localforge/config.env`, `LOCALFORGE_GITHUB_TOKEN`); LocalForge only ever hands it to
  `git` for one push (as an HTTP header on the command line), never writes it into the repository's
  config or a remote URL, and never prints it.
- Whether a connector is *used* is decided per project folder: `<project>/.localforge/connectors.json`.
  A connector is off for a project until it's switched on there.
- Nothing is ever pushed without the user confirming a preview of it (branch, remote, files, commits,
  message). Pushing to `main`/`master` shows a warning and needs a second, explicit confirmation.
  The per-project "after each task" switch only *offers* that preview when a task changed files.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

from localforge import config, memory

GITHUB_TOKEN_ENV = "LOCALFORGE_GITHUB_TOKEN"
TOKEN_PAGE = "https://github.com/settings/tokens/new?scopes=repo&description=LocalForge"
PROTECTED_BRANCHES = {"main", "master"}
GIT_TIMEOUT = 120
CATALOG = [
    {"id": "github", "name": "GitHub", "description": "Commit and push this project's changes to its GitHub repository."},
]
_FILE = "connectors.json"


# --- per project ---------------------------------------------------------------------------------

def project_settings(root: Path) -> dict:
    try:
        data = json.loads((memory.project_dir(root) / _FILE).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def set_project(root: Path, connector: str, **values: bool) -> dict:
    data = project_settings(root)
    entry = dict(data.get(connector) or {})
    entry.update({k: bool(v) for k, v in values.items() if v is not None})
    if not entry.get("enabled"):
        entry["auto_upload"] = False  # nothing runs automatically for a connector that's off
    data[connector] = entry
    (memory.ensure_dir(root) / _FILE).write_text(json.dumps(data, indent=2))
    return entry


def enabled(root: Path, connector: str) -> bool:
    return bool((project_settings(root).get(connector) or {}).get("enabled"))


def auto_upload(root: Path) -> bool:
    entry = project_settings(root).get("github") or {}
    return bool(entry.get("enabled") and entry.get("auto_upload"))


# --- the GitHub account --------------------------------------------------------------------------

def github_token() -> str:
    return os.environ.get(GITHUB_TOKEN_ENV, "").strip()


def verify_github(token: str, timeout: float = 15.0) -> tuple[str | None, str]:
    """(login, "") when GitHub accepts the token, else (None, why). The token goes in a header only."""
    req = urllib.request.Request(
        "https://api.github.com/user",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "User-Agent": "localforge"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return str(json.load(resp).get("login") or "") or None, ""
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return None, "GitHub rejected that token (it may be expired, revoked, or copied incompletely)"
        return None, f"GitHub answered {exc.code}"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return None, f"couldn't reach GitHub ({getattr(exc, 'reason', exc)})"


def connect_github(token: str) -> tuple[bool, str]:
    token = token.strip()
    if not re.fullmatch(r"[A-Za-z0-9_]{20,255}", token):
        return False, "That doesn't look like a GitHub token. Copy the whole token GitHub showed you (it starts with ghp_ or github_pat_)."
    login, why = verify_github(token)
    if not login:
        return False, f"Not saved: {why}."
    config.save({GITHUB_TOKEN_ENV: token, "LOCALFORGE_GITHUB_LOGIN": login})
    return True, f"Connected to GitHub as {login}."


def disconnect_github() -> None:
    config.save({GITHUB_TOKEN_ENV: "", "LOCALFORGE_GITHUB_LOGIN": ""})


# --- git -----------------------------------------------------------------------------------------

def _git(root: Path, *args: str, token: str = "") -> subprocess.CompletedProcess:
    cmd = ["git"]
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        cmd += ["-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {basic}"]
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    return subprocess.run([*cmd, *args], cwd=root, capture_output=True, text=True, timeout=GIT_TIMEOUT, env=env, stdin=subprocess.DEVNULL)


def _clean(text: str, token: str = "") -> str:
    text = text.strip()
    if token:
        text = text.replace(token, "***")
    text = re.sub(r"(https?://)[^@/\s]+@", r"\1", text)  # credentials inside a URL
    return text[-300:]


def git_status(root: Path) -> dict:
    """What the GitHub card shows. Never raises."""
    try:
        if _git(root, "rev-parse", "--is-inside-work-tree").returncode != 0:
            return {"is_repo": False}
        # symbolic-ref also names the branch of a brand-new repository with no commits yet
        ref = _git(root, "symbolic-ref", "--short", "-q", "HEAD")
        branch = ref.stdout.strip() if ref.returncode == 0 else "HEAD"
        remote = _clean(_git(root, "remote", "get-url", "origin").stdout)
        changes = len([l for l in _git(root, "status", "--porcelain").stdout.splitlines() if l.strip()])
        ahead_out = _git(root, "rev-list", "--count", "@{u}..HEAD")
        ahead = int(ahead_out.stdout.strip()) if ahead_out.returncode == 0 and ahead_out.stdout.strip().isdigit() else None
        return {"is_repo": True, "branch": branch, "remote": remote, "on_github": "github.com" in remote, "changes": changes, "ahead": ahead}
    except (OSError, subprocess.SubprocessError):
        return {"is_repo": False, "error": "git isn't available"}


def _problem(root: Path, status: dict) -> str:
    if not github_token():
        return "GitHub isn't connected. Open Connectors and connect it first."
    if not status.get("is_repo"):
        return "This folder isn't a git repository yet. Run `git init` and add a GitHub remote (`git remote add origin <url>`), then try again."
    if not status.get("remote"):
        return "This repository has no `origin` remote. Add your GitHub repository with `git remote add origin <url>`, then try again."
    if not status.get("on_github"):
        return f"`origin` isn't a GitHub repository ({status['remote']}), so the GitHub connector can't push to it."
    if (status.get("branch") or "HEAD") == "HEAD":
        return "No branch is checked out (detached HEAD). Check out a branch, then try again."
    return ""


def fingerprint(root: Path) -> str:
    """What exactly would be pushed: the changed files and the commit at HEAD. A push confirmed against
    one fingerprint is refused if the project changed in between (a task wrote more files, say)."""
    head = _git(root, "rev-parse", "-q", "--verify", "HEAD").stdout.strip()
    return head + "\n" + _git(root, "status", "--porcelain").stdout


def preview(root: Path, message: str = "") -> dict:
    """Everything the user is asked to confirm before a push: where to, which files, which commits."""
    status = git_status(root)
    problem = _problem(root, status)
    if problem:
        return {"ok": False, "problem": problem}
    files = [l.rstrip() for l in _git(root, "status", "--porcelain").stdout.splitlines() if l.strip()]
    unpushed = []
    if status.get("ahead"):
        unpushed = _git(root, "log", "--oneline", "-n", "10", "@{u}..HEAD").stdout.splitlines()
    elif status.get("ahead") is None:  # no upstream yet: everything on the branch goes up
        unpushed = _git(root, "log", "--oneline", "-n", "10").stdout.splitlines()
    branch = status["branch"]
    return {
        "ok": True, "branch": branch, "remote": status["remote"], "protected": branch in PROTECTED_BRANCHES,
        "files": files[:50], "file_count": len(files), "unpushed": unpushed, "new_branch": status.get("ahead") is None,
        "message": " ".join((message or "").split())[:200] or "Update from LocalForge",
        "nothing": not files and status.get("ahead") == 0, "fingerprint": fingerprint(root),
    }


def upload(root: Path, message: str, allow_protected: bool = False) -> tuple[bool, str]:
    """Commit everything that changed and push the current branch to origin. (ok, what happened).
    Only ever called after the user confirmed a `preview`; main/master also needs `allow_protected`."""
    token = github_token()
    status = git_status(root)
    problem = _problem(root, status)
    if problem:
        return False, problem
    branch = status["branch"]
    if branch in PROTECTED_BRANCHES and not allow_protected:
        return False, f"Not pushed: `{branch}` is the main branch, and pushing to it needs your explicit confirmation."
    committed = ""
    if status.get("changes"):
        _git(root, "add", "-A")
        msg = " ".join((message or "Update from LocalForge").split())[:200] or "Update from LocalForge"
        done = _git(root, "commit", "-m", msg)
        if done.returncode != 0:
            return False, f"Commit failed: {_clean(done.stderr or done.stdout)}"
        committed = f"Committed “{msg}”. "
    elif status.get("ahead") == 0:
        return True, "Nothing to upload: no changes, and GitHub already has every commit."
    push = _git(root, "push", "-u", "origin", branch, token=token)
    if push.returncode != 0:
        why = _clean(push.stderr or push.stdout, token)
        hint = " The branch on GitHub has commits you don't have: pull them first." if "rejected" in why or "fetch first" in why else ""
        return False, f"{committed}Push failed: {why}.{hint}"
    return True, f"{committed}Pushed `{branch}` to GitHub."


def summary(root: Path) -> list[dict]:
    """Every connector with its account and per-project state, for the app."""
    settings = project_settings(root)
    token = github_token()
    out = []
    for item in CATALOG:
        entry = settings.get(item["id"]) or {}
        row = {**item, "connected": bool(token), "account": os.environ.get("LOCALFORGE_GITHUB_LOGIN", "") if token else "",
               "enabled": bool(entry.get("enabled")), "auto_upload": bool(entry.get("enabled") and entry.get("auto_upload")),
               "token_page": TOKEN_PAGE}
        # the status (and so the branch, shown in the top bar) whether or not the connector is on here
        row["status"] = git_status(root)
        out.append(row)
    return out


# --- asking in the chat --------------------------------------------------------------------------

_UPLOAD_REQUEST = re.compile(
    r"^\s*(?:(?:please|pls|can you|could you|now|ok|okay|go ahead and|and)\s+)*"
    r"(?:commit\s*(?:and|&|\+|,)?\s*push|push|upload|sync)\b"
    r"(?:\s+(?:it|this|that|them|everything|all|my|the|our|these|changes?|work|code|files?|project|repo|repository|up|now|please|to|on|into|github|origin|remote|branch))*"
    r"\s*(?:[:\-–]\s*.*|(?:with\s+(?:the\s+)?)?(?:commit\s+)?message\s*[:=]?\s*.*|[.!?]*)\s*$",
    re.I | re.S,
)


def wants_upload(text: str) -> bool:
    """A chat message that only asks to commit and push ("commit and push", "push my changes to GitHub",
    "upload to github: fix login"). Anything with more to it is a task for the orchestrator."""
    text = text.strip()
    if not text or len(text) > 300 or "\n" in text:
        return False
    if not re.search(r"github|push|commit", text, re.I):
        return False  # "upload the file" / "sync the data" are tasks, not git
    return bool(_UPLOAD_REQUEST.match(text))


def message_from(text: str) -> str:
    """The commit message the user gave, if any: in quotes, after "message", or after a colon/dash."""
    quoted = re.search(r"[\"“'‘](.+?)[\"”'’]", text)
    if quoted:
        return quoted.group(1).strip()
    after = re.search(r"(?:message\s*[:=]?|[:\-–])\s*(.+)$", text, re.I)
    return after.group(1).strip() if after else ""
