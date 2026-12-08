"""Persists user setup choices (API keys, default frontier model) to
~/.config/localforge/config.env so `localforge setup` only has to run once.
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

CONFIG_DIR = Path(os.environ.get("LOCALFORGE_CONFIG_DIR", Path.home() / ".config" / "localforge"))
CONFIG_FILE = CONFIG_DIR / "config.env"

FRONTIER_PROVIDERS: dict[str, str | None] = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "gemini": "GEMINI_API_KEY",
    # An open-weight model can itself be the orchestrator -- served locally
    # via Ollama, routed through LiteLLM's "ollama/<model>" convention, and
    # needing no API key at all. This is the only provider with `None` here.
    "local": None,
}
FRONTIER_API_KEY_ENV_VARS = [v for v in FRONTIER_PROVIDERS.values() if v] + ["AWS_ACCESS_KEY_ID"]  # Bedrock

# Persists which frontier model localforge should use by default, so `run`
# doesn't have to re-ask or silently guess from whatever API keys happen to
# be in the environment.
FRONTIER_MODEL_ENV_VAR = "LOCALFORGE_FRONTIER_MODEL"

# Persists the chosen CLI color theme (see theme.py) so it only has to be
# picked once, via `localforge theme`.
THEME_ENV_VAR = "LOCALFORGE_THEME"
# The "Decision" model: the small local model that makes the pass/fail call on delegated work (a
# Jev-style decision model or any judge). "auto" / unset = a dedicated judge if installed, else another
# installed model. Saved per project beside the other models (project_models.py).
DECISION_MODEL_ENV_VAR = "LOCALFORGE_DECISION_MODEL"

# Curated model choices per provider, offered during setup so a user can
# pick e.g. Sonnet or Fable instead of always getting the first entry. The
# first entry in each list is the default. The Anthropic list is a full,
# verified lineup; OpenAI/Gemini only get one entry each here because we
# don't have an equally reliable/current lineup to offer without risking a
# stale or invented model id -- "Other" (a free-text model id) is always
# offered alongside these in the UI as the escape hatch. The "local" list
# suggests large-enough Ollama models known to support tool calling
# reasonably well -- the orchestrator role delegates via tool calls, which
# most small open-weight models handle unreliably; "Other" lets a user try
# a different one anyway.
# Image-generation models by provider, for the "image" task type (see
# delegate_target.py). Only providers with an image API appear: Anthropic has
# none. Every id below is one LiteLLM's own model list marks as an image
# generation model. LiteLLM routes a bare OpenAI id to OpenAI, and needs the
# gemini/ prefix for Google AI Studio (same rule as the Gemini text models).
IMAGE_MODEL_CHOICES: dict[str, list[str]] = {
    "openai": ["gpt-image-1", "gpt-image-1-mini"],
    # Newest first. With a key, provider_check.gemini_image_models() replaces
    # this with what the key can actually use (still only ids LiteLLM can call).
    "gemini": [
        "gemini/gemini-3.1-flash-image-preview",
        "gemini/gemini-2.5-flash-image",
        "gemini/gemini-3-pro-image-preview",
        # (Imagen 3 used to be last here; LiteLLM's model list no longer has it, so offering it
        # would hand the user a model that can't be called. Every entry must stay in that list:
        # tests/test_setup_flow.py::test_every_curated_gemini_image_model_is_one_litellm_knows.)
    ],
}

# Image generation through a provider's own CLI login (a subscription, no API
# key), which needs the provider's CLI to have an image tool of its own.
# Only OpenAI's Codex does (a built-in `image_gen` tool on a ChatGPT login).
# Claude has no image model at all, and Gemini's CLI only gets one from an
# extension. The "model" is a label: the CLI picks the actual image model.
IMAGE_CLI_CHOICES: dict[str, list[str]] = {
    "openai": ["codex-image"],
}

FRONTIER_MODEL_CHOICES: dict[str, list[str]] = {
    "anthropic": ["claude-opus-5", "claude-sonnet-5", "claude-haiku-4-5-20251001", "claude-fable-5-1"],
    "openai": ["gpt-5"],
    # "gemini/" is LiteLLM's route to Google AI Studio (a key from
    # aistudio.google.com). A bare "gemini-2.5-pro" goes to Vertex AI instead,
    # which needs Google Cloud credentials -- so an AI Studio key never worked.
    # With a key, /model and /setup list the models it can actually use (see
    # cli._gemini_models); these are the fallback.
    "gemini": ["gemini/gemini-2.5-pro", "gemini/gemini-2.5-flash"],
    "local": ["ollama/llama3.1:70b", "ollama/qwen2.5:72b"],
}
FRONTIER_DEFAULT_MODELS = {provider: choices[0] for provider, choices in FRONTIER_MODEL_CHOICES.items()}

# How localforge authenticates to the frontier provider. "api_key" is
# pay-per-token billing against a key you paste in; "cli_login" shells out to
# the provider's own already-logged-in CLI, drawing on whatever subscription
# that account has instead of separate API charges.
AUTH_METHOD_ENV_VAR = "LOCALFORGE_AUTH_METHOD"
# Which provider the saved model/auth choice belongs to -- needed because CLI
# login routes by provider, not by a LiteLLM model string.
FRONTIER_PROVIDER_ENV_VAR = "LOCALFORGE_FRONTIER_PROVIDER"
AUTH_API_KEY = "api_key"
AUTH_CLI_LOGIN = "cli_login"
AUTH_LOCAL = "local"  # an open-weight orchestrator: no key, no login
ORCHESTRATOR_EFFORT_ENV_VAR = "LOCALFORGE_ORCHESTRATOR_EFFORT"
DEFAULT_ORCHESTRATOR_EFFORT = "medium"

# Per-provider first-party CLI that supports account/subscription login.
#   command       : executable to look for on PATH
#   headless_args : args that make it take a prompt on argv and print a reply
#   json_args     : args that additionally make it emit machine-readable output
#   envelope      : "json"  -> stdout is one JSON object
#                   "jsonl" -> stdout is newline-delimited JSON events
#   result_key    : (json) key holding the reply text
#   usage_key     : (json) key holding token counts
#   model_flag    : flag that selects the model for the run
#   isolation_args: args that switch off the CLI's own agent tools (shell,
#                   file edits, web, MCP connectors). The CLI is the
#                   *orchestrator* here: it plans and delegates through
#                   localforge's tools only. Left on, `claude -p` could run
#                   Bash/Edit/Write in the user's folder and reach their
#                   Slack/M365/Docs connectors -- verified live. Web access
#                   comes from localforge's own web_search/fetch_url instead,
#                   so it works the same under an API key.
#   Flags below were checked against each project's own published docs.
#   Anthropic is additionally verified live end to end; the other two are
#   probed at runtime (cli_transport.available/logged_in) rather than
#   assumed, so a wrong guess surfaces as "not installed / not logged in"
#   with install instructions instead of a cryptic failure.
FRONTIER_CLI_AUTH: dict[str, dict] = {
    "anthropic": {
        "command": "claude",
        "login_args": ["auth", "login"],  # opens the browser to sign in again (`claude auth login`)
        "headless_args": ["-p"],
        # Verified live: with these the model reports no tools at all and
        # each step is one Haiku turn (~$0.005). Without them `claude -p`
        # loaded the user's own ~/.claude settings -- there, `advisorModel:
        # opus` -- so ordinary steps were sent on to Opus (75% of a step's
        # cost, invisible in `usage`). `--setting-sources project` in the
        # empty temp cwd loads no settings at all; the user's Claude Code
        # setup is untouched. `--tools` is variadic, so it must be followed
        # by another option, never the prompt. No `--disallowed-tools
        # advisor`: `--tools ""` already removes every tool, and newer
        # `claude` versions reject a deny rule naming an unknown tool
        # ("matches no known tool") and refuse to answer at all.
        "isolation_args": [
            "--tools", "", "--setting-sources", "project", "--strict-mcp-config",
        ],
        "prompt_via_stdin": True,
        # Which Claude model to run. Without it `claude -p` uses Claude Code's
        # own default, silently ignoring the model picked in setup (a real bug).
        "model_flag": "--model",
        # How hard Claude thinks on each orchestration step. Most steps are
        # routine ("call the next tool"), and thinking tokens are billed like
        # output, so the default is medium (LOCALFORGE_ORCHESTRATOR_EFFORT
        # overrides: low, medium, high, xhigh, max).
        "effort_flag": "--effort",
        # localforge's own instructions replace Claude Code's default system
        # prompt (~8,100 tokens per step, measured live; ~1,960 with ours).
        "system_prompt_flag": "--system-prompt",
        "json_args": ["--output-format", "json"],
        # Live streaming (verified live): text arrives as stream_event /
        # content_block_delta / text_delta; the last `result` event carries
        # the same fields as the json envelope. --verbose is required with
        # stream-json in -p mode.
        "stream_args": ["--output-format", "stream-json", "--verbose", "--include-partial-messages"],
        "envelope": "json",
        "result_key": "result",
        "usage_key": "usage",
        "install_hint": "https://claude.com/claude-code",
        "login_hint": "run `claude login`",
        "verified": True,
    },
    "openai": {
        # `codex exec --json` emits JSON Lines; the reply arrives as an
        # item.completed event whose item.type is "agent_message".
        "command": "codex",
        "headless_args": ["exec"],
        # Read-only sandbox: no file writes or shell side effects. Codex's web
        # search is off unless --search is passed. --skip-git-repo-check
        # because it runs in an empty scratch directory (see cli_transport).
        # From Codex's docs, not verified live.
        "isolation_args": ["--sandbox", "read-only", "--skip-git-repo-check"],
        "model_flag": "--model",  # from Codex's docs, not verified live
        "json_args": ["--json"],
        "envelope": "jsonl",
        "result_key": "text",
        "usage_key": "usage",
        "install_hint": "https://developers.openai.com/codex/cli",
        "login_hint": "run `codex login` and sign in with your ChatGPT account",
        "login_args": ["login"],  # opens the browser to sign in with ChatGPT (`codex login`)
        "verified": False,
    },
    "gemini": {
        # Single JSON object: {"response": ..., "stats": {...}}
        "command": "gemini",
        "headless_args": ["-p"],
        # No verified flag to switch its tools off; it still runs in an empty
        # scratch directory, so its file tools see nothing of the user's.
        "isolation_args": [],
        "model_flag": "--model",  # from gemini-cli's docs, not verified live
        "json_args": ["--output-format", "json"],
        "envelope": "json",
        "result_key": "response",
        "usage_key": "stats",
        "install_hint": "https://github.com/google-gemini/gemini-cli",
        "login_hint": "run `gemini` once and sign in with your Google account",
        "verified": False,
    },
}


# Where to create an API key for each provider. There's no public OAuth/
# browser-login flow any of these providers expose for third-party CLI
# tools to authenticate on a user's behalf (unlike e.g. GitHub's device
# flow) -- this is a plain convenience: opened automatically when a key is
# needed and none is found yet, so the user lands on the right page instead
# of navigating there manually, then still pastes the key themselves.
FRONTIER_CONSOLE_URLS: dict[str, str] = {
    "anthropic": "https://console.anthropic.com/settings/keys",
    "openai": "https://platform.openai.com/api-keys",
    "gemini": "https://aistudio.google.com/app/apikey",
}


# Google AI Studio keys are often exported as GOOGLE_API_KEY; LiteLLM reads
# either name, so localforge accepts either too.
GEMINI_KEY_ALIASES = ("GOOGLE_API_KEY",)


# The paid providers offered by name ("Choose your paid model"); any other LiteLLM model can still be
# typed by hand. None of them is the default: with nothing chosen, nothing is assumed.
PAID_PROVIDERS = ("anthropic", "openai", "gemini")


def default_frontier_model() -> str:
    """The planning model to use when none is given: the one saved, else the first model of a paid
    provider whose key is already set, else "" (nothing chosen yet -- setup asks; no vendor is
    assumed)."""
    if saved := os.environ.get(FRONTIER_MODEL_ENV_VAR):
        return litellm_model_id(saved)
    login = os.environ.get(FRONTIER_PROVIDER_ENV_VAR)
    if os.environ.get(AUTH_METHOD_ENV_VAR) == AUTH_CLI_LOGIN and login in PAID_PROVIDERS:
        return FRONTIER_DEFAULT_MODELS[login]  # a saved sign-in: that provider's own model
    for provider in PAID_PROVIDERS:
        env_var = FRONTIER_PROVIDERS.get(provider)
        if env_var and os.environ.get(env_var):
            return FRONTIER_DEFAULT_MODELS[provider]
    return ""


def litellm_model_id(model: str) -> str:
    """The id LiteLLM routes to the right place. A bare Gemini id (saved by
    an older localforge, or typed by hand) would go to Vertex AI rather than
    AI Studio."""
    return f"gemini/{model}" if model.startswith("gemini-") else model


def load() -> None:
    """Load saved config into the environment, without overriding vars the
    user already set for this shell session.
    """
    if CONFIG_FILE.exists():
        load_dotenv(CONFIG_FILE, override=False)
    if not os.environ.get(FRONTIER_PROVIDERS["gemini"]):
        for alias in GEMINI_KEY_ALIASES:
            if os.environ.get(alias):
                os.environ[FRONTIER_PROVIDERS["gemini"]] = os.environ[alias]
                break
    if saved := os.environ.get(FRONTIER_MODEL_ENV_VAR):
        os.environ[FRONTIER_MODEL_ENV_VAR] = litellm_model_id(saved)


def save(values: dict[str, str]) -> None:
    """Merge `values` into the saved config file, creating it if needed."""
    from localforge import locks

    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    # Another window may be saving too: re-read under a lock, then replace the file whole.
    with locks.config_lock():
        existing: dict[str, str] = {}
        if CONFIG_FILE.exists():
            for line in CONFIG_FILE.read_text().splitlines():
                if "=" in line and not line.startswith("#"):
                    key, _, val = line.partition("=")
                    existing[key] = val

        existing.update(values)
        locks.atomic_write(CONFIG_FILE, "".join(f"{k}={v}\n" for k, v in existing.items()), mode=0o600)  # contains API keys
    # Apply to this process too: load() never overrides what's already in the
    # environment, so inside a session /setup or /model would otherwise keep
    # using the old values until localforge restarts.
    os.environ.update(values)
