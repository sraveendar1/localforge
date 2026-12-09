"""Keys never reach a model, a command the model runs, or the screen.

LocalForge loads the user's API keys and connector tokens into its own environment (config.env), and
the user's shell may carry more (OPENAI_API_KEY, AWS_SECRET_ACCESS_KEY, ...). Three rules:

1. A command a model runs (`run_command`, and the checks LocalForge runs after a build) starts
   without them: `child_env()` drops every variable that names a secret. Git still gets the GitHub
   token, but only as per-command settings for git itself (connectors.git_env), never as a readable
   variable. A project's own tests that need a key can be given it explicitly with
   LOCALFORGE_PASS_ENV=NAME1,NAME2.
2. Anything read back for a model -- command output, file contents, search results -- has every
   known secret value replaced by `***` (`redact`), so a key that sits in a file in the project or is
   printed by a tool still doesn't reach the model, its transcript, memory or the chat.
3. The files that hold them are refused to the model's tools (Workspace.resolve already keeps it in the
   project and out of `.localforge/`; approvals.py never auto-approves reading them) and config.env is
   written readable by the user only (mode 600).
"""

from __future__ import annotations

import os
import re

PASS_ENV = "LOCALFORGE_PASS_ENV"
MIN_SECRET_LEN = 8  # shorter values are too likely to be ordinary words to blank out

_SECRET_NAME = re.compile(
    r"(API_?KEY|_KEY$|^KEY$|TOKEN|SECRET|PASSWORD|PASSWD|PASSPHRASE|CREDENTIAL|PRIVATE|AUTH|SESSION|COOKIE|"
    r"^AWS_|^AZURE_|^GOOGLE_APPLICATION|^GH_|^GITHUB_|^HF_|^HUGGING|^OPENAI|^ANTHROPIC|^GEMINI|^MISTRAL|^GROQ|"
    r"^COHERE|^REPLICATE|^TOGETHER|^DEEPSEEK|^XAI_|^NPM_TOKEN|^PYPI|^TWINE|DATABASE_URL|_DSN$)",
    re.IGNORECASE,
)
# Values that look like keys even when the variable's name doesn't say so.
_SECRET_VALUE = re.compile(
    r"\b(sk-(ant-|proj-)?[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|gho_[A-Za-z0-9]{20,}"
    r"|xox[abpr]-[A-Za-z0-9-]{10,}|ntn_[A-Za-z0-9]{20,}|secret_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}"
    r"|AKIA[0-9A-Z]{16}|hf_[A-Za-z0-9]{20,}|glpat-[A-Za-z0-9_-]{20,})\b"
)
# NAME=value / NAME: value where the name says it's a secret (a project's .env, a YAML config): the
# value is masked whatever it looks like.
_ASSIGNMENT = re.compile(
    r"(?im)^(\s*(?:\d+\s+)?(?:export\s+)?[\"']?[A-Z0-9_.-]*(?:API_?KEY|TOKEN|SECRET|PASSWORD|PASSWD|PRIVATE_KEY|ACCESS_KEY|CREDENTIALS?)[A-Z0-9_.-]*[\"']?\s*[=:]\s*[\"']?)([^\s\"']{6,})"
)
_NOT_SECRET = {"SSH_AUTH_SOCK", "XAUTHORITY", "GPG_AGENT_INFO", "LOCALFORGE_PASS_ENV", "LOCALFORGE_GITHUB_LOGIN",
               "PYTEST_CURRENT_TEST", "GIT_TERMINAL_PROMPT"}


def is_secret_name(name: str) -> bool:
    return name not in _NOT_SECRET and bool(_SECRET_NAME.search(name))


def _passed() -> set[str]:
    return {n.strip() for n in os.environ.get(PASS_ENV, "").split(",") if n.strip()}


def child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """The environment for a process a model can see the output of: no secrets (unless the user listed
    them in LOCALFORGE_PASS_ENV), plus `extra` (e.g. git's per-command settings)."""
    keep = _passed()
    env = {k: v for k, v in os.environ.items() if k in keep or not is_secret_name(k)}
    env.update(extra or {})
    return env


def secret_values() -> list[str]:
    """Every secret value LocalForge knows of right now, longest first (so a key containing another
    is blanked whole)."""
    values = {v.strip() for k, v in os.environ.items() if is_secret_name(k) and len(v.strip()) >= MIN_SECRET_LEN}
    return sorted(values, key=len, reverse=True)


def redact(text: str) -> str:
    """`text` with every known secret value, and anything shaped like a well-known key, replaced by ***."""
    if not text:
        return text
    for value in secret_values():
        if value in text:
            text = text.replace(value, "***")
    text = _ASSIGNMENT.sub(lambda m: m.group(1) + "***", text)
    return _SECRET_VALUE.sub("***", text)
