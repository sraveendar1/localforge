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
import time
from pathlib import Path

from localforge import config, memory

GITHUB_TOKEN_ENV = "LOCALFORGE_GITHUB_TOKEN"
NOTION_TOKEN_ENV = "LOCALFORGE_NOTION_TOKEN"
SLACK_TOKEN_ENV = "LOCALFORGE_SLACK_TOKEN"
WORDPRESS_TOKEN_ENV = "LOCALFORGE_WORDPRESS_TOKEN"
TOKEN_PAGE = "https://github.com/settings/tokens/new?scopes=repo&description=LocalForge"
PROTECTED_BRANCHES = {"main", "master"}
GIT_TIMEOUT = 120
CATALOG = [
    {"id": "github", "name": "GitHub", "description": "Commit and push this project's changes to its GitHub repository."},
    {"id": "notion", "name": "Notion", "description": "Sync data from Notion to this project.",
     "token_page": "https://www.notion.so/profile/integrations",
     "token_hint": "ntn_… (an internal integration's secret; share the pages it should see with it)"},
    {"id": "slack", "name": "Slack", "description": "Fetch data from Slack for this project.",
     "token_page": "https://api.slack.com/apps",
     "token_hint": "xoxb-… (a bot token from your Slack app's OAuth & Permissions page)"},
    {"id": "wordpress", "name": "WordPress", "description": "Fetch data from WordPress for this project.",
     "token_page": "https://wordpress.org/documentation/article/application-passwords/",
     "token_hint": "username:application password (Users → Profile → Application Passwords)", "needs_url": True},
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


def tls_verify():
    """What httpx should trust: this computer's own certificate store (truststore), so a network whose
    proxy or antivirus re-signs secure traffic with its own root still works -- falling back to the
    certificates httpx carries itself (certifi)."""
    try:
        import ssl

        import truststore

        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:  # noqa: BLE001 - truststore missing or the OS store unusable: use the bundled list
        return True


def verify_github(token: str, timeout: float = 15.0) -> tuple[str | None, str]:
    """(login, "") when GitHub accepts the token and it can push, else (None, why). The token goes in
    a header only. Uses httpx (it carries its own certificate bundle): Python's built-in client in the
    packaged Mac app can't find the system certificates, so every token looked unreachable."""
    import httpx

    try:
        resp = httpx.get(
            "https://api.github.com/user",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "User-Agent": "localforge"},
            timeout=timeout,
            verify=tls_verify(),
        )
    except httpx.HTTPError as exc:
        text = str(exc)
        if "CERTIFICATE_VERIFY_FAILED" in text or "certificate" in text.lower():
            return None, ("couldn't make a trusted connection to GitHub: something on this network (a company proxy, "
                          f"VPN or antivirus) is replacing GitHub's certificate. Ask IT to trust it, or try another network ({text[:120]})")
        return None, f"couldn't reach GitHub ({text[:160]}). Check your internet connection or VPN, then try again"
    if resp.status_code in (401, 403):
        return None, "GitHub rejected that token (it may be expired, revoked, or copied incompletely)"
    if resp.status_code != 200:
        return None, f"GitHub answered {resp.status_code}"
    try:
        login = str(resp.json().get("login") or "")
    except ValueError:
        return None, "GitHub's answer couldn't be read"
    # A classic token lists its scopes in this header; without "repo" (or "public_repo") it can sign in
    # but every push fails. Fine-grained tokens don't send it, and are checked at the first push instead.
    scopes = resp.headers.get("x-oauth-scopes")
    if scopes is not None:
        granted = {x.strip() for x in scopes.split(",") if x.strip()}
        if not granted & {"repo", "public_repo"}:
            return None, ("this classic token can't push code: it doesn't have the **repo** scope. Edit the token on "
                          "GitHub (Settings → Developer settings → Tokens (classic)), tick **repo**, save, and paste it again")
    return login or None, "" if login else "GitHub didn't say which account the token belongs to"


def clean_token(raw: str) -> str:
    """The token out of whatever was pasted: whitespace and line breaks, quotes, or a `token `/`Bearer ` prefix."""
    text = re.sub(r"\s+", " ", raw or "").strip().strip("'\"`").strip()
    text = re.sub(r"^(?:token|bearer)\s+", "", text, flags=re.I)
    return text.replace(" ", "")


def connect_github(token: str) -> tuple[bool, str]:
    token = clean_token(token)
    if not re.fullmatch(r"[A-Za-z0-9_]{20,255}", token):
        return False, "That doesn't look like a GitHub token. Copy the whole token GitHub showed you (it starts with ghp_ or github_pat_)."
    login, why = verify_github(token)
    if not login:
        return False, f"Not saved: {why}."
    config.save({GITHUB_TOKEN_ENV: token, "LOCALFORGE_GITHUB_LOGIN": login})
    return True, f"Connected to GitHub as {login}."


def disconnect_github() -> None:
    config.save({GITHUB_TOKEN_ENV: "", "LOCALFORGE_GITHUB_LOGIN": ""})


# --- Notion, Slack, WordPress accounts ---------------------------------------------------------------
# Each is verified against the service before anything is saved, like GitHub. The token goes in a
# header, never a URL, and is never put in an event or message.

def notion_token() -> str:
    return os.environ.get(NOTION_TOKEN_ENV, "").strip()


def _reach_error(service: str, exc: Exception) -> str:
    text = str(exc)
    if "CERTIFICATE_VERIFY_FAILED" in text or "certificate" in text.lower():
        return (f"couldn't make a trusted connection to {service}: something on this network (a company proxy, VPN "
                f"or antivirus) is replacing {service}'s certificate. Ask IT to trust it, or try another network")
    return f"couldn't reach {service} ({text[:160]}). Check your internet connection or VPN, then try again"


def verify_notion(token: str, timeout: float = 15.0) -> tuple[str | None, str]:
    """(workspace name, "") when Notion accepts the token, else (None, why)."""
    import httpx

    try:
        resp = httpx.get("https://api.notion.com/v1/users/me",
                         headers={"Authorization": f"Bearer {token}", "Notion-Version": "2022-06-28", "User-Agent": "localforge"},
                         timeout=timeout, verify=tls_verify())
    except httpx.HTTPError as exc:
        return None, _reach_error("Notion", exc)
    if resp.status_code in (401, 403):
        return None, "Notion rejected that token (it may be expired, revoked, or copied incompletely)"
    if resp.status_code != 200:
        return None, f"Notion answered {resp.status_code}"
    try:
        data = resp.json()
    except ValueError:
        return None, "Notion's answer couldn't be read"
    if data.get("type") != "bot":
        return None, "that isn't an integration's token; create an internal integration and copy its secret"
    bot = data.get("bot") or {}
    name = str(bot.get("workspace_name") or data.get("name") or "your workspace")
    return name, ""


def connect_notion(token: str) -> tuple[bool, str]:
    token = clean_token(token)
    if not re.fullmatch(r"(ntn_|secret_)[A-Za-z0-9]{20,}", token):
        return False, "That doesn't look like a Notion integration secret (it starts with ntn_ or secret_)."
    workspace, why = verify_notion(token)
    if not workspace:
        return False, f"Not saved: {why}."
    config.save({NOTION_TOKEN_ENV: token, "LOCALFORGE_NOTION_WORKSPACE": workspace})
    return True, f"Connected to Notion ({workspace}). Share the pages LocalForge may read with the integration in Notion."


def disconnect_notion() -> None:
    config.save({NOTION_TOKEN_ENV: "", "LOCALFORGE_NOTION_WORKSPACE": ""})


def slack_token() -> str:
    return os.environ.get(SLACK_TOKEN_ENV, "").strip()


def verify_slack(token: str, timeout: float = 15.0) -> tuple[str | None, str]:
    """(team name, "") when Slack accepts the token, else (None, why)."""
    import httpx

    try:
        resp = httpx.post("https://slack.com/api/auth.test", headers={"Authorization": f"Bearer {token}", "User-Agent": "localforge"},
                          timeout=timeout, verify=tls_verify())
    except httpx.HTTPError as exc:
        return None, _reach_error("Slack", exc)
    if resp.status_code != 200:
        return None, f"Slack answered {resp.status_code}"
    try:
        data = resp.json()
    except ValueError:
        return None, "Slack's answer couldn't be read"
    if not data.get("ok"):
        error = str(data.get("error", "unknown"))
        return None, {"invalid_auth": "Slack rejected that token", "token_revoked": "that token was revoked",
                      "account_inactive": "that app or account is inactive"}.get(error, f"Slack said {error}")
    return str(data.get("team") or data.get("team_id") or "your workspace"), ""


def connect_slack(token: str) -> tuple[bool, str]:
    token = clean_token(token)
    if not re.fullmatch(r"xox[bp]-[A-Za-z0-9-]{20,}", token):
        return False, "That doesn't look like a Slack token (a bot token starts with xoxb-)."
    team, why = verify_slack(token)
    if not team:
        return False, f"Not saved: {why}."
    config.save({SLACK_TOKEN_ENV: token, "LOCALFORGE_SLACK_TEAM": team})
    return True, f"Connected to Slack ({team})."


def disconnect_slack() -> None:
    config.save({SLACK_TOKEN_ENV: "", "LOCALFORGE_SLACK_TEAM": ""})


def wordpress_token() -> str:
    return os.environ.get(WORDPRESS_TOKEN_ENV, "").strip()


def _wordpress_auth(token: str) -> str:
    """WordPress's own Application Passwords are "username:password" (Basic auth); anything else is
    sent as a bearer token (sites with a token plugin)."""
    if ":" in token:
        user, _, password = token.partition(":")
        return "Basic " + base64.b64encode(f"{user.strip()}:{password.strip()}".encode()).decode()
    return f"Bearer {token}"


def verify_wordpress(token: str, url: str, timeout: float = 15.0) -> tuple[str | None, str]:
    """(user name, "") when the site accepts the credentials, else (None, why)."""
    import httpx

    try:
        resp = httpx.get(f"{url.rstrip('/')}/wp-json/wp/v2/users/me", headers={"Authorization": _wordpress_auth(token), "User-Agent": "localforge"},
                         timeout=timeout, verify=tls_verify(), follow_redirects=False)
    except httpx.HTTPError as exc:
        return None, _reach_error("WordPress", exc)
    if resp.status_code in (401, 403):
        return None, "the site rejected those credentials (check the username and the application password)"
    if resp.status_code == 404:
        return None, "that address has no WordPress REST API (check the site address)"
    if resp.status_code != 200:
        return None, f"the site answered {resp.status_code}"
    try:
        data = resp.json()
    except ValueError:
        return None, "the site's answer couldn't be read (is it a WordPress site?)"
    return str(data.get("name") or data.get("slug") or data.get("id") or "") or None, "" if data else "no user in the answer"


def connect_wordpress(token: str, url: str) -> tuple[bool, str]:
    token = " ".join((token or "").split()) if ":" in (token or "") else clean_token(token)
    url = (url or "").strip().rstrip("/")
    if not token:
        return False, "Paste your username and application password as username:password."
    if not re.fullmatch(r"https://[^\s/$.?#][^\s]*|http://(localhost|127\.0\.0\.1)(:\d+)?(/[^\s]*)?", url):
        return False, "Give the site's full address starting with https:// (e.g. https://example.com)."
    user, why = verify_wordpress(token, url)
    if not user:
        return False, f"Not saved: {why}."
    config.save({WORDPRESS_TOKEN_ENV: token, "LOCALFORGE_WORDPRESS_USER": user, "LOCALFORGE_WORDPRESS_URL": url})
    return True, f"Connected to {url} as {user}."


def disconnect_wordpress() -> None:
    config.save({WORDPRESS_TOKEN_ENV: "", "LOCALFORGE_WORDPRESS_USER": "", "LOCALFORGE_WORDPRESS_URL": ""})


# One place for every connector's account: (is connected, who/where, connect, disconnect).
def account(connector: str) -> tuple[bool, str]:
    if connector == "github":
        return bool(github_token()), os.environ.get("LOCALFORGE_GITHUB_LOGIN", "")
    if connector == "notion":
        return bool(notion_token()), os.environ.get("LOCALFORGE_NOTION_WORKSPACE", "")
    if connector == "slack":
        return bool(slack_token()), os.environ.get("LOCALFORGE_SLACK_TEAM", "")
    if connector == "wordpress":
        site = os.environ.get("LOCALFORGE_WORDPRESS_URL", "")
        user = os.environ.get("LOCALFORGE_WORDPRESS_USER", "")
        return bool(wordpress_token()), f"{user} at {site}" if user and site else site
    return False, ""


def connect(connector: str, token: str, url: str = "") -> tuple[bool, str]:
    if connector == "github":
        return connect_github(token)
    if connector == "notion":
        return connect_notion(token)
    if connector == "slack":
        return connect_slack(token)
    if connector == "wordpress":
        return connect_wordpress(token, url)
    return False, f"Unknown connector {connector!r}."


def disconnect(connector: str) -> str:
    name = next((c["name"] for c in CATALOG if c["id"] == connector), connector)
    {"github": disconnect_github, "notion": disconnect_notion, "slack": disconnect_slack,
     "wordpress": disconnect_wordpress}.get(connector, lambda: None)()
    return f"Disconnected from {name}. The token was removed from LocalForge (revoke it at {name} too if you no longer need it)."


# --- git -----------------------------------------------------------------------------------------

def _git(root: Path, *args: str, token: str = "") -> subprocess.CompletedProcess:
    cmd = ["git"]
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        cmd += [
            "-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {basic}",
            # don't let a stale password saved in the keychain (or an SSH key) be used instead of the token
            "-c", "credential.helper=",
            # a repository cloned over SSH is pushed over https, so the token is what signs the push
            "-c", "url.https://github.com/.insteadOf=git@github.com:",
            "-c", "url.https://github.com/.insteadOf=ssh://git@github.com/",
        ]
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    return subprocess.run([*cmd, *args], cwd=root, capture_output=True, text=True, timeout=GIT_TIMEOUT, env=env, stdin=subprocess.DEVNULL)


# A `git` command the model runs through run_command that talks to GitHub, and one that rewrites
# git's own (global or credential) settings. The first gets the connector's token (see git_env), the
# second is refused (see Workspace.run_command).
GIT_NETWORK = re.compile(r"\bgit\b[^|;&\n]*\b(push|pull|fetch|clone|ls-remote)\b")
GIT_SETTINGS = re.compile(r"\bgit\b[^|;&\n]*\bconfig\b[^|;&\n]*(--global|--system|\bcredential\.|\bcore\.sshCommand)")


def _auth_pairs(token: str) -> list[tuple[str, str]]:
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return [
        ("http.https://github.com/.extraheader", f"AUTHORIZATION: basic {basic}"),
        ("credential.helper", ""),
        ("url.https://github.com/.insteadOf", "git@github.com:"),
        ("url.https://github.com/.insteadOf", "ssh://git@github.com/"),
    ]


def git_env(root: Path, command: str) -> dict[str, str]:
    """Extra environment for a git command the *model* runs, so its `git push` works the way the
    Connectors card's push does. Before this, only the card carried the token: the model's push
    failed with "could not read Username", and it then edited the user's global git settings
    (credential.helper, a made-up user.name/email) trying to fix it, round after round.

    The token goes in as per-process git settings (GIT_CONFIG_*), never written to any config file
    or URL, and only for a command that talks to GitHub, and only when the user switched GitHub on
    for this project. Commit identity comes from the connected account when git has none."""
    env: dict[str, str] = {"GIT_TERMINAL_PROMPT": "0"}
    token = github_token()
    if token and enabled(root, "github") and GIT_NETWORK.search(command or ""):
        pairs = _auth_pairs(token)
        env["GIT_CONFIG_COUNT"] = str(len(pairs))
        for i, (key, value) in enumerate(pairs):
            env[f"GIT_CONFIG_KEY_{i}"] = key
            env[f"GIT_CONFIG_VALUE_{i}"] = value
    if token and os.environ.get("LOCALFORGE_GITHUB_LOGIN", "").strip() and re.search(r"\bgit\b[^|;&\n]*\b(commit|merge|rebase|cherry-pick|revert|tag|am)\b", command or ""):
        # missing or placeholder identity (e.g. a made-up user.email@example.com): sign as the GitHub account
        try:
            who = commit_identity(root)
        except (OSError, subprocess.SubprocessError):
            who = {"use": None}
        if who.get("use"):
            env["GIT_AUTHOR_NAME"] = env["GIT_COMMITTER_NAME"] = who["use"]["name"]
            env["GIT_AUTHOR_EMAIL"] = env["GIT_COMMITTER_EMAIL"] = who["use"]["email"]
    return env


def scrub_secrets(text: str) -> str:
    """Take the GitHub token (and the encoded form git sends) out of anything shown to a model."""
    token = github_token()
    if not token:
        return text
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return text.replace(basic, "***").replace(token, "***")


def failed_git_hint(root: Path, command: str, output: str) -> str:
    """After a failed `git push/pull/fetch/clone` run by the model: what is wrong, and what NOT to do."""
    low = output.lower()
    auth = any(m in low for m in ("could not read username", "authentication failed", "terminal prompts disabled",
                                  "permission denied", "403", "401", "repository not found", "invalid username"))
    if not auth and not any(m in low for m in ("rejected", "non-fast-forward", "fetch first")):
        return ""
    if auth and not (github_token() and enabled(root, "github")):
        why = ("GitHub isn't connected for this project, so git had no credentials. Ask the user to connect GitHub "
               "(Connectors → GitHub: token, then tick this project).")
    elif auth:
        why = push_hint(output).strip() or "GitHub didn't accept the saved token."
    else:
        why = push_hint(output).strip()
    return ("\n[localforge: " + why + " LocalForge already supplies the GitHub credentials for git commands: do not run "
            "`git config` for credentials, the keychain, user.name or user.email, and do not try other credential "
            "helpers. Fix the cause named here, or stop and tell the user what they need to do.]")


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
        # from the last fetch (no network here): commits on GitHub this folder doesn't have yet
        behind_out = _git(root, "rev-list", "--count", "HEAD..@{u}")
        behind = int(behind_out.stdout.strip()) if behind_out.returncode == 0 and behind_out.stdout.strip().isdigit() else None
        return {"is_repo": True, "branch": branch, "remote": remote, "on_github": "github.com" in remote, "changes": changes,
                "ahead": ahead, "behind": behind}
    except (OSError, subprocess.SubprocessError):
        return {"is_repo": False, "error": "git isn't available"}


_git_check_cache: dict | None = None


def git_check(refresh: bool = False) -> dict:
    """Is a working `git` installed? {"ok", "version", "why", "install"}. On a Mac without Apple's
    command-line tools, /usr/bin/git exists but only prints "xcrun: error: invalid active developer
    path", so every git step failed and looked like "not a repository" -- a likely cause of
    "the push connector doesn't work even with the token"."""
    global _git_check_cache
    if _git_check_cache is not None and not refresh:
        return _git_check_cache
    import shutil
    import sys

    how = ("Install Apple's command-line tools (LocalForge can open the installer)" if sys.platform == "darwin" else
           "Install Git for Windows from https://git-scm.com/download/win" if os.name == "nt" else
           "Install git with your package manager (e.g. sudo apt install git)")
    path = shutil.which("git")
    if not path:
        result = {"ok": False, "version": "", "why": "git isn't installed on this computer.", "install": how}
    else:
        try:
            proc = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
            out = (proc.stdout + proc.stderr).strip()
        except (OSError, subprocess.SubprocessError) as exc:
            proc, out = None, str(exc)
        if proc is not None and proc.returncode == 0 and out.startswith("git version"):
            result = {"ok": True, "version": out.split()[-1] if out.split() else "", "why": "", "install": ""}
        elif "xcrun" in out or "developer" in out.lower():
            result = {"ok": False, "version": "", "why": "git needs Apple's command-line developer tools, which aren't installed.", "install": how}
        else:
            result = {"ok": False, "version": "", "why": f"git didn't run: {out[:200]}", "install": how}
    _git_check_cache = result
    return result


def install_git() -> tuple[bool, str]:
    """Start installing git where the system can: on a Mac, Apple's own installer for the command-line
    tools (its dialog asks the user; nothing is downloaded by LocalForge). Elsewhere, say how."""
    import sys

    if git_check(refresh=True)["ok"]:
        return True, "git is already installed."
    if sys.platform == "darwin":
        try:
            subprocess.Popen(["xcode-select", "--install"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as exc:
            return False, f"Couldn't open Apple's installer ({exc}). Run `xcode-select --install` in Terminal."
        return True, ("Apple's installer for the command-line tools (which include git) is opening: click Install, then "
                      "come back and press Check again. It takes a few minutes.")
    if os.name == "nt":
        return False, "Download and run Git for Windows from https://git-scm.com/download/win, then press Check again."
    return False, "Install git with your package manager (for example `sudo apt install git`), then press Check again."


BRANCH_NAME = re.compile(r"^(?!/|.*(\.\.|//|@\{|\\))[A-Za-z0-9._/-]{1,100}(?<![./])$")


def suggest_branch(text: str = "") -> str:
    """A branch name from what the work is about: "localforge/add-login-page"."""
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    stop = {"the", "a", "an", "to", "for", "and", "of", "on", "in", "with", "please", "can", "you", "i", "want", "lets", "let", "us"}
    slug = "-".join([w for w in words if w not in stop][:5]) or time.strftime("work-%Y%m%d")
    return f"localforge/{slug}"[:60].rstrip("-/")


def start_branch(root: Path, name: str) -> tuple[bool, str]:
    """Create a branch from where this folder is now and switch to it (or switch to it if it already
    exists), so the work happens off main. Changes not committed yet come along."""
    name = (name or "").strip()
    if not BRANCH_NAME.match(name) or name.endswith(".lock"):
        return False, "That isn't a valid branch name (letters, numbers, - _ . / only)."
    check = git_check()
    if not check["ok"]:
        return False, f"{check['why']} {check['install']}."
    status = git_status(root)
    if not status.get("is_repo"):
        return False, "This folder isn't a git repository yet: link it to GitHub (or create one) first."
    if status.get("branch") == name:
        return True, f"Already working on `{name}`."
    exists = _git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}").returncode == 0
    has_commit = _git(root, "rev-parse", "--verify", "--quiet", "HEAD").returncode == 0
    if exists:
        done = _git(root, "checkout", name)
    elif has_commit:
        done = _git(root, "checkout", "-b", name)
    else:
        done = _git(root, "checkout", "--orphan", name)  # a brand-new repository: nothing to branch from yet
    if done.returncode != 0:
        return False, f"Couldn't switch to `{name}`: {_clean(done.stderr or done.stdout)}"
    return True, (f"Switched to `{name}`." if exists else f"Created branch `{name}` and switched to it. "
                  "Work here, then Review & push sends it to GitHub as its own branch (main isn't touched).")


def _problem(root: Path, status: dict) -> str:
    if not github_token():
        return "GitHub isn't connected. Open Connectors and connect it first."
    if not (check := git_check())["ok"]:
        return f"{check['why']} {check['install']}, then try again."
    if not status.get("is_repo"):
        return "This folder isn't linked to GitHub yet: in Connectors, link it to an existing repository or create a new one."
    if not status.get("remote"):
        return "This repository isn't linked to GitHub yet: in Connectors, link it to an existing repository or create a new one."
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


_PLACEHOLDER_EMAIL = re.compile(r"@(example\.(com|org|net)|localhost|localdomain)$|\.local$|^$|@[^.]+$", re.I)


def _github_identity() -> tuple[str, str] | None:
    """(name, email) of the connected GitHub account: its login and GitHub's private no-reply address."""
    login = os.environ.get("LOCALFORGE_GITHUB_LOGIN", "").strip()
    token = github_token()
    if not login:
        return None
    user_id = ""
    if token:
        try:
            resp = _github("GET", "/user", token)
            if resp.status_code == 200:
                data = resp.json()
                user_id = str(data.get("id") or "")
                login = str(data.get("login") or login)
        except Exception:  # noqa: BLE001 - fall back to the older no-reply form
            pass
    email = f"{user_id}+{login}@users.noreply.github.com" if user_id else f"{login}@users.noreply.github.com"
    return login, email


def commit_identity(root: Path) -> dict:
    """Who a commit made here would be signed as, and whether that looks like a placeholder.
    Reported: pushes came out as "sanjayclaude" -- a model had once set a made-up global user.name and
    user.email@example.com, and every commit since used it. A placeholder is replaced by the connected
    GitHub account for the connector's own commits (`upload`), and the preview says so."""
    name = _git(root, "config", "user.name").stdout.strip()
    email = _git(root, "config", "user.email").stdout.strip()
    placeholder = bool(_PLACEHOLDER_EMAIL.search(email)) or not name
    info = {"name": name, "email": email, "placeholder": placeholder, "use": None}
    if placeholder and (account := _github_identity()):
        info["use"] = {"name": account[0], "email": account[1]}
    return info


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
        "ok": True, "branch": branch, "remote": status["remote"],
        "protected": branch in PROTECTED_BRANCHES and not first_push_to_new_repo(root, status),
        "files": files[:50], "file_count": len(files), "unpushed": unpushed, "new_branch": status.get("ahead") is None,
        "message": " ".join((message or "").split())[:200] or "Update from LocalForge",
        "nothing": not files and status.get("ahead") == 0, "fingerprint": fingerprint(root),
        "identity": commit_identity(root) if files else None,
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
    if branch in PROTECTED_BRANCHES and not allow_protected and not first_push_to_new_repo(root, status):
        return False, f"Not pushed: `{branch}` is the main branch, and pushing to it needs your explicit confirmation."
    committed = ""
    if status.get("changes"):
        _git(root, "add", "-A")
        msg = " ".join((message or "Update from LocalForge").split())[:200] or "Update from LocalForge"
        who = commit_identity(root)
        signer = ["-c", f"user.name={who['use']['name']}", "-c", f"user.email={who['use']['email']}"] if who["use"] else []
        done = _git(root, *signer, "commit", "-m", msg)
        if done.returncode != 0:
            return False, f"Commit failed: {_clean(done.stderr or done.stdout)}"
        committed = f"Committed “{msg}”. "
    elif status.get("ahead") == 0:
        return True, "Nothing to upload: no changes, and GitHub already has every commit."
    push = _git(root, "push", "-u", "origin", branch, token=token)
    if push.returncode != 0:
        why = _clean(push.stderr or push.stdout, token)
        hint = push_hint(why)
        return False, f"{committed}Push failed: {why}.{hint}"
    return True, f"{committed}Pushed `{branch}` to GitHub."


def push_hint(why: str) -> str:
    """What to do about a refused push, in words."""
    low = why.lower()
    if "rejected" in low or "fetch first" in low or "non-fast-forward" in low:
        return " The branch on GitHub has commits you don't have: pull them first."
    if "403" in low or "permission to" in low or "denied" in low:
        return (" Your token can't write to this repository. For a classic token, tick **repo**; for a fine-grained one, "
                "add this repository and give it Contents: Read and write. Then reconnect GitHub in Connectors.")
    if "401" in low or "authentication failed" in low or "could not read username" in low:
        return " GitHub didn't accept the saved token (expired or revoked?). Reconnect GitHub in Connectors with a new one."
    if "not found" in low or "repository not found" in low:
        return " GitHub can't see this repository with your token: check the remote URL, and that the token can access private repositories."
    return ""


# --- one-click repository creation ---------------------------------------------------------------

REPO_NAME = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
DEFAULT_GITIGNORE = """# Added by LocalForge when it created this repository. Edit freely.
.env
.env.*
*.pem
*.key
.DS_Store
__pycache__/
*.pyc
.venv/
venv/
node_modules/
dist/
build/
.localforge/
"""


def suggested_repo_name(root: Path) -> str:
    """The folder's name, made into a valid repository name."""
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(root).name).strip("-.") or "project"
    return name[:100]


def first_push_to_new_repo(root: Path, status: dict | None = None) -> bool:
    """The repository was just created by LocalForge and nothing has been pushed to it yet: its
    `main` holds nothing to overwrite, so the first push isn't treated as a risky push to main."""
    status = status or git_status(root)
    created = (project_settings(root).get("github") or {}).get("created_remote")
    return bool(created) and created == status.get("remote") and status.get("ahead") is None


def _github(method: str, path: str, token: str, body: dict | None = None):
    import httpx

    return httpx.request(
        method, f"https://api.github.com{path}", json=body, timeout=20.0, verify=tls_verify(),
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "User-Agent": "localforge"},
    )


def create_repo(root: Path, name: str, private: bool = True) -> tuple[bool, str]:
    """Create a GitHub repository for this folder and link it as `origin`: `git init` on `main` if
    needed, a .gitignore if there is none, a commit identity if git has none, then the repository on
    GitHub, then the link. Everything that can be checked is checked before anything is created.
    Returns (ok, what happened)."""
    import httpx

    token = github_token()
    if not token:
        return False, "GitHub isn't connected. Paste a token in Connectors first."
    name = (name or "").strip() or suggested_repo_name(root)
    if not REPO_NAME.match(name):
        return False, "Use only letters, numbers, dots, dashes and underscores in the repository name."
    status = git_status(root)
    if status.get("error"):
        return False, "git isn't installed on this computer. Install it (on a Mac: xcode-select --install), then try again."
    if status.get("is_repo") and status.get("remote"):
        return False, f"This folder is already linked to {status['remote']}, so there's nothing to create."

    # 1. the folder (harmless if the GitHub step fails afterwards)
    if not status.get("is_repo"):
        made = _git(root, "init", "-b", "main")
        if made.returncode != 0:  # git older than 2.28 has no -b
            made = _git(root, "init")
            _git(root, "symbolic-ref", "HEAD", "refs/heads/main")
        if made.returncode != 0:
            return False, f"Couldn't make this folder a git repository: {_clean(made.stderr or made.stdout)}"
    ignore = Path(root) / ".gitignore"
    if not ignore.exists():
        try:
            ignore.write_text(DEFAULT_GITIGNORE)
        except OSError:
            pass  # not essential: the push review still lists every file before anything is sent

    # 2. the repository on GitHub
    try:
        resp = _github("POST", "/user/repos", token, {"name": name, "private": bool(private), "auto_init": False})
    except httpx.HTTPError as exc:
        return False, f"Couldn't reach GitHub ({str(exc)[:160]}). Nothing was created on GitHub."
    if resp.status_code == 422:
        return False, f"You already have a repository called {name} on GitHub. Pick another name."
    if resp.status_code in (401, 403, 404):
        return False, ("Your token isn't allowed to create repositories. For a classic token, tick **repo**; for a "
                       "fine-grained one, give it \"Administration: Read and write\" on your account. Then reconnect GitHub.")
    if resp.status_code != 201:
        return False, f"GitHub answered {resp.status_code}; nothing was created."
    data = resp.json()
    url = str(data.get("clone_url") or (str(data.get("html_url") or "") + ".git"))
    owner = (data.get("owner") or {})

    # 3. link it, and give git an author if it has none (GitHub's private no-reply address)
    linked = _git(root, "remote", "add", "origin", url)
    if linked.returncode != 0:
        return False, f"Created {data.get('html_url')} on GitHub, but couldn't link this folder to it: {_clean(linked.stderr)}"
    if not _git(root, "config", "user.email").stdout.strip() and owner.get("login"):
        _git(root, "config", "user.email", f"{owner.get('id')}+{owner['login']}@users.noreply.github.com")
        if not _git(root, "config", "user.name").stdout.strip():
            _git(root, "config", "user.name", str(owner["login"]))
    settings = project_settings(root)
    entry = dict(settings.get("github") or {})
    entry.update(enabled=True, created_remote=_clean(url))
    settings["github"] = entry
    (memory.ensure_dir(root) / _FILE).write_text(json.dumps(settings, indent=2))
    kind = "private" if data.get("private", private) else "public"
    return True, f"Created the {kind} repository {data.get('html_url') or name} and linked this folder to it."


# --- an existing GitHub repository: link this folder to it, and pull ---------------------------
#
# Asked for: "once I connect to Git, I should be able to link a new folder to a Git repo if the repo
# exists... sync it locally to the new folder, meaning push and pull". Pushing already goes through the
# reviewed push card; these add the link and the pull. The token reaches git the same way (`_git`).

_REPO_REF = re.compile(r"(?:github\.com[:/])?([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$")


def parse_repo(text: str) -> str | None:
    """"owner/name" from an https or SSH GitHub URL or a bare owner/name, else None."""
    text = (text or "").strip()
    m = _REPO_REF.search(text)
    if not m or ("/" in text and "github.com" not in text and text.count("/") != 1):
        return None
    return f"{m.group(1)}/{m.group(2)}"


def list_repos(token: str | None = None) -> tuple[bool, list[dict] | str]:
    """The repositories the token can reach (owner's, collaborator's, organisations'), newest first."""
    import httpx

    token = token or github_token()
    if not token:
        return False, "GitHub isn't connected. Paste a token in Connectors first."
    try:
        resp = _github("GET", "/user/repos?per_page=100&sort=updated&affiliation=owner,collaborator,organization_member", token)
    except httpx.HTTPError as exc:
        return False, f"Couldn't reach GitHub ({str(exc)[:160]})."
    if resp.status_code != 200:
        return False, f"GitHub answered {resp.status_code} when listing your repositories."
    return True, [
        {"full_name": r.get("full_name"), "private": bool(r.get("private")), "default_branch": r.get("default_branch") or "main",
         "updated_at": r.get("pushed_at") or r.get("updated_at") or "", "description": (r.get("description") or "")[:140]}
        for r in resp.json() if r.get("full_name")
    ]


def _resolve_repo(full_name: str, token: str):
    """(clone url, default branch, is it empty) from GitHub, or a message saying why not."""
    import httpx

    try:
        resp = _github("GET", f"/repos/{full_name}", token)
    except httpx.HTTPError as exc:
        return None, f"Couldn't reach GitHub ({str(exc)[:160]}). Nothing was changed."
    if resp.status_code == 404:
        return None, (f"{full_name} wasn't found, or your token can't see it. Check the name; for a private repository "
                      "the token needs **repo** (classic) or access to that repository (fine-grained).")
    if resp.status_code != 200:
        return None, f"GitHub answered {resp.status_code}; nothing was changed."
    data = resp.json()
    return (str(data.get("clone_url") or f"https://github.com/{full_name}.git"), str(data.get("default_branch") or "main"),
            int(data.get("size") or 0) == 0), ""


def link_repo(root: Path, repo: str) -> tuple[bool, str]:
    """Link this folder to an existing GitHub repository and bring its files down.

    - an empty folder, or one with no commits yet: becomes a checkout of the repository's default
      branch; files already here stay, as changes to review and push (a file that exists in both
      stops it, with the names, before anything is overwritten);
    - a folder already on git with its own history: linked as `origin` and fetched, nothing merged
      (Pull does that, and says so if both sides changed);
    - a folder already linked somewhere else: refused.
    Returns (ok, what happened)."""
    token = github_token()
    if not token:
        return False, "GitHub isn't connected. Paste a token in Connectors first."
    full_name = parse_repo(repo)
    if not full_name:
        return False, "Give the repository as owner/name or paste its GitHub address (https://github.com/owner/name)."
    status = git_status(root)
    if status.get("error"):
        return False, "git isn't installed on this computer. Install it (on a Mac: xcode-select --install), then try again."
    if status.get("is_repo") and status.get("remote"):
        if parse_repo(status["remote"]) == full_name:
            return True, f"This folder is already linked to {full_name}."
        return False, f"This folder is already linked to {status['remote']}. Unlink it first (git remote remove origin) to link another."
    found, why = _resolve_repo(full_name, token)
    if found is None:
        return False, why
    url, branch, empty = found

    if not status.get("is_repo"):
        made = _git(root, "init", "-b", branch)
        if made.returncode != 0:
            made = _git(root, "init")
            _git(root, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
        if made.returncode != 0:
            return False, f"Couldn't make this folder a git repository: {_clean(made.stderr or made.stdout)}"
    linked = _git(root, "remote", "add", "origin", url)
    if linked.returncode != 0:
        return False, f"Couldn't link this folder: {_clean(linked.stderr or linked.stdout)}"
    _remember_link(root)
    if empty:
        return True, f"Linked to {full_name}. It's empty on GitHub, so there was nothing to bring down; push this project to fill it."
    fetched = _git(root, "fetch", "origin", token=token)
    if fetched.returncode != 0:
        _git(root, "remote", "remove", "origin")
        return False, f"Couldn't download {full_name}: {_clean(fetched.stderr or fetched.stdout, token)}.{push_hint(fetched.stderr or '')} Nothing was changed."

    has_commits = _git(root, "rev-parse", "-q", "--verify", "HEAD").returncode == 0
    if has_commits:
        return True, (f"Linked to {full_name} and downloaded its history. This folder already had its own commits, so nothing "
                      "was merged: use Pull to combine them, or Review & push to send yours.")
    # No local history: check out the repository's branch. Local files that GitHub also has would be
    # overwritten, so git refuses -- say which, change nothing.
    checkout = _git(root, "checkout", "-B", branch, "--track", f"origin/{branch}")
    if checkout.returncode != 0:
        clash = re.findall(r"^\s+(\S.*)$", checkout.stderr, re.M)[:8]
        _git(root, "remote", "remove", "origin")
        names = ", ".join(clash) if clash else _clean(checkout.stderr)
        return False, (f"Not linked: these files exist both here and in {full_name}, and bringing GitHub's down would "
                       f"overwrite yours: {names}. Move or rename them, then link again. Nothing was changed.")
    local = len([l for l in _git(root, "status", "--porcelain").stdout.splitlines() if l.strip()])
    extra = f" {local} file{'s' if local != 1 else ''} that were already here show as changes to review and push." if local else ""
    return True, f"Linked to {full_name} and brought down `{branch}`.{extra}"


def _remember_link(root: Path) -> None:
    settings = project_settings(root)
    entry = dict(settings.get("github") or {})
    entry.update(enabled=True)
    settings["github"] = entry
    (memory.ensure_dir(root) / _FILE).write_text(json.dumps(settings, indent=2))


def pull(root: Path, merge: bool = False) -> dict:
    """Bring this branch up to date with GitHub. Fast-forward only, unless `merge`: then a merge
    commit, and if both sides changed the same lines the merge is undone and the files are named --
    nothing half-merged is ever left behind. Returns {ok, message, needs_merge?, conflicts?}."""
    token = github_token()
    status = git_status(root)
    if problem := _problem(root, status):
        return {"ok": False, "message": problem}
    branch = status["branch"]
    fetched = _git(root, "fetch", "origin", token=token)
    if fetched.returncode != 0:
        why = _clean(fetched.stderr or fetched.stdout, token)
        return {"ok": False, "message": f"Couldn't reach GitHub: {why}.{push_hint(fetched.stderr or '')}"}
    if _git(root, "rev-parse", "-q", "--verify", "@{u}").returncode != 0:
        if _git(root, "rev-parse", "-q", "--verify", f"origin/{branch}").returncode != 0:
            return {"ok": True, "message": f"`{branch}` isn't on GitHub yet, so there's nothing to pull. Push it first."}
        _git(root, "branch", f"--set-upstream-to=origin/{branch}", branch)
    behind = int((_git(root, "rev-list", "--count", "HEAD..@{u}").stdout or "0").strip() or 0)
    if behind == 0:
        return {"ok": True, "message": f"`{branch}` is already up to date with GitHub."}
    files = len([l for l in _git(root, "diff", "--name-only", "HEAD", "@{u}").stdout.splitlines() if l.strip()])
    what = f"{behind} new commit{'s' if behind != 1 else ''} ({files} file{'s' if files != 1 else ''})"
    ff = _git(root, "merge", "--ff-only", "@{u}")
    if ff.returncode == 0:
        return {"ok": True, "message": f"Pulled {what} into `{branch}`."}
    err = (ff.stderr or ff.stdout or "").lower()
    if "would be overwritten" in err or "local changes" in err:
        names = re.findall(r"^\s+(\S.*)$", ff.stderr, re.M)[:8]
        return {"ok": False, "message": (f"Not pulled: you have unsaved changes to files GitHub also changed ({', '.join(names) or 'see git status'}). "
                                         "Push or set them aside first. Nothing was changed.")}
    if not merge:
        return {"ok": False, "needs_merge": True,
                "message": f"Both this folder and GitHub have new commits on `{branch}`. Pull and merge to combine them (a merge commit), or push yours first."}
    merged = _git(root, "merge", "--no-edit", "@{u}")
    if merged.returncode == 0:
        return {"ok": True, "message": f"Pulled and merged {what} into `{branch}`."}
    conflicts = [l for l in _git(root, "diff", "--name-only", "--diff-filter=U").stdout.splitlines() if l.strip()]
    _git(root, "merge", "--abort")
    return {"ok": False, "conflicts": conflicts,
            "message": (f"Not merged: these files changed in different ways here and on GitHub: {', '.join(conflicts[:8]) or 'see git status'}. "
                        "Nothing was changed. Ask LocalForge to reconcile them, or resolve them in your editor.")}


def summary(root: Path) -> list[dict]:
    """Every connector with its own account and per-project state, for the app."""
    settings = project_settings(root)
    out = []
    for item in CATALOG:
        entry = settings.get(item["id"]) or {}
        connected, who = account(item["id"])
        row = {**item, "connected": connected, "account": who if connected else "",
               "enabled": bool(entry.get("enabled")), "auto_upload": bool(entry.get("enabled") and entry.get("auto_upload"))}
        if item["id"] == "github":
            # the status (and so the branch, shown in the top bar) whether or not the connector is on here
            row.update(token_page=TOKEN_PAGE, suggested_name=suggested_repo_name(root), status=git_status(root),
                       git=git_check())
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
