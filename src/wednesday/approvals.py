"""Which commands can run without asking, and GodMode.

Approving `git status` or `pytest` for the hundredth time teaches people to click "yes" without
reading, which is exactly what makes the one dangerous command slip through. So:

- A command made only of read-only pieces (`git status`, `git log`, `ls`, `cat`, `--version`...)
  runs without a prompt. This is decided by rules, never by a model. Test runners and builds are
  NOT read-only: they execute the project's code, which a model just wrote.
- Anything that changes something is asked about, as before. With a Decision model the user chose
  (pinned, so an explicit choice), an unfamiliar command can be judged read-only by that model
  instead (`decide.decide`, at high confidence); it can only ever say "read-only, run it" for a
  command that passed the hard checks below, and anything it isn't sure about is still asked.
- Writes, deletes, pushes, installs, `sudo`, redirections into files, pipes into a shell: always
  asked (unless GodMode).

GodMode is the "dangerously skip permissions" switch: every approval is answered yes, for this
session only, never saved, and shown as a red banner the whole time. Workspace confinement, the
monthly image budget and the refusal to edit git's global settings still apply: those are limits,
not questions.
"""

from __future__ import annotations

import os
import re
import shlex
import threading

SMART_ENV = "WEDNESDAY_SMART_APPROVE"  # "on" (default): read-only by rules; "model": also ask the Decision model; "off"

# Pieces that only read. Matched against each part of a compound command (split on && || ; |).
_READ_ONLY = re.compile(
    r"""^(
        (ls|ll|pwd|cat|head|tail|wc|file|stat|du|df|tree|which|where|whoami|uname|date|echo|true|false
         |grep|rg|ag|sort|uniq|cut|diff|cmp|basename|dirname|realpath|readlink|nl|column|less|more|jq|yq)\b
      | find\b(?!.*\s-(delete|exec|execdir|ok|fprint|fls)\b)
      | git\s+(status|log|diff|show|branch(\s+(-a|-r|-v|-vv|--list|--show-current|--all|--remotes))*\s*$|remote(\s+(-v|show\s+\S+|get-url\s+\S+))?\s*$
              |rev-parse|ls-files|ls-tree|describe|shortlog|blame|reflog(\s+show)?|tag(\s+(-l|--list))?\s*$|stash\s+(list|show)
              |config\s+(--get|--list|-l|--get-all)\b|grep|cat-file|count-objects|whatchanged|for-each-ref|name-rev|merge-base|version|help)\b
      | (python3?|node|npm|pnpm|yarn|uv|cargo|go|rustc|java|ruby|pip3?|poetry|deno|bun|tsc|gcc|clang|make)\s+(--version|-V|version)\b
      | (npm|pnpm|yarn)\s+(ls|list|outdated)\b | cargo\s+tree\b | go\s+list\b
      | (uv\s+)?pip3?\s+(list|show|freeze)\b | uv\s+(tree|--version)\b | ollama\s+(list|ps|show)\b
      | cd\s+[^\s;&|]+
    )""",
    re.VERBOSE | re.IGNORECASE,
)
# Never without asking, whatever a model thinks.
_DANGER = re.compile(
    r"(^|[\s;&|(])(rm|rmdir|mv|cp|dd|mkfs\w*|chmod|chown|chgrp|ln|sudo|su|doas|kill|pkill|killall|shutdown|reboot|truncate|shred"
    r"|tee|install|curl|wget|scp|rsync|ssh|nc|ncat|eval|exec|source|crontab|launchctl|systemctl|open|xdg-open|osascript)\b"
    r"|\bgit\s+(push|reset|clean|checkout|switch|restore|rebase|merge|commit|am|apply|rm|mv|stash(\s+(push|pop|drop|clear))?|tag\s+-d"
    r"|branch\s+-[dDmM]|config\s+(?!--get|--list|-l)|remote\s+(add|remove|rm|set-url|rename)|submodule|filter-branch|gc|prune|fetch|pull|clone)\b"
    r"|\b(npm|pnpm|yarn|pip3?|uv|poetry|cargo|go|brew|apt(-get)?|gem|bun)\s+(install|i|add|remove|uninstall|update|upgrade|publish|sync|get|run(?!\s+(test|lint|typecheck)))\b"
    r"|\bsed\s+(-\w*i|--in-place)|\bperl\s+-\w*i|>|`|\$\(|\|\s*(sh|bash|zsh|python3?|node|perl|ruby)\b",
    re.IGNORECASE,
)
# Reading outside the project, a variable, or anything that looks like a secret is never automatic:
# the output goes to a model (often a paid one), and API keys live in ~/.config/wednesday/config.env.
_PRIVATE = re.compile(
    r"\$|(^|[\s=])~|(^|\s)/|\.\.|\b(env|printenv|set|export|declare|history)\b|\.env\b|config\.env|\.ssh|id_rsa|id_ed25519|"
    r"credential|secret|token|password|\.pem\b|\.key\b|\.netrc|\.aws|\.npmrc|\.pypirc|keychain|\.localforge|\.wednesday",
    re.IGNORECASE,
)
_SAFE_REDIRECT = re.compile(r"\s*(2>&1|[12]?>\s*/dev/null|&>\s*/dev/null)")


def mode() -> str:
    value = os.environ.get(SMART_ENV, "on").strip().lower()
    return value if value in ("on", "model", "off") else "on"


def _parts(command: str) -> list[str]:
    cleaned = _SAFE_REDIRECT.sub(" ", command or "")
    return [p.strip() for p in re.split(r"&&|\|\||;|\|", cleaned) if p.strip()]


def dangerous(command: str) -> bool:
    return bool(_DANGER.search(_SAFE_REDIRECT.sub(" ", command or "")))


def read_only(command: str) -> bool:
    """True only when every piece of the command just reads (rules only)."""
    if not command or not command.strip() or "\n" in command.strip() or dangerous(command):
        return False
    if _PRIVATE.search(_SAFE_REDIRECT.sub(" ", command)):
        return False
    try:
        shlex.split(command)  # unbalanced quotes: don't guess
    except ValueError:
        return False
    parts = _parts(command)
    return bool(parts) and all(_READ_ONLY.match(p) for p in parts)


def runs_without_asking(command: str, model: str | None = None) -> tuple[bool, str]:
    """(run it now, why). Read-only by rules; with SMART_ENV=model or a pinned Decision model, an
    unfamiliar command that passed the hard checks may be judged read-only by that model."""
    current = mode()
    if current == "off":
        return False, ""
    if read_only(command):
        return True, "read-only command"
    if dangerous(command) or not command.strip():
        return False, ""
    from wednesday import decide

    if current != "model" and not decide.pinned_model_available():
        return False, ""
    verdict = decide.decide(
        "Does this shell command only READ information (no file changes, no installs, no network writes, "
        "no process or system changes)?",
        {"read_only": "it only reads or reports; running it changes nothing",
         "changes": "it changes files, settings, packages, processes or anything else, or you aren't sure"},
        default="changes",
        context=f"Command: {command}",
        min_confidence=0.9,
        model=model,
    )
    if verdict.choice == "read_only" and verdict.source == "model":
        return True, f"judged read-only by {verdict.model}"
    return False, ""


# --- GodMode -------------------------------------------------------------------------------------

_god = False


def god_mode() -> bool:
    return _god


def set_god_mode(on: bool) -> None:
    """Session only: never saved, so a new window or a restart always starts with it off."""
    global _god
    _god = bool(on)


# --- Who may skip asking ------------------------------------------------------------------------

# Input into another app (a click, typed text, a key combination): Opensky's rule, kept by the user's
# choice, is that nothing approves it but a person, every time -- not GodMode, not Auto-approve, not
# "always allow". One wrong click in someone's browser or mail can't be undone like a file change can.
ALWAYS_ASKED = frozenset({"desktop_input"})


def skips_asking(kind: str, auto: bool = False, always_allow=(), always_ask=("push",)) -> bool:
    """Whether a request of this kind goes ahead without a prompt. One rule for the desktop app, the
    terminal and background tasks: `always_ask` kinds (pushes; the app adds deletes) skip only in
    GodMode, and ALWAYS_ASKED kinds never do."""
    if kind in ALWAYS_ASKED:
        return False
    if _god:
        return True
    return kind not in always_ask and (auto or kind in always_allow)


def may_always_allow(kind: str) -> bool:
    """Whether "(a)lways allow" may cover this kind for the rest of the session."""
    return kind not in ALWAYS_ASKED and kind != "delete"


# A picture to show with the next request on this thread (the area a desktop click or typing will
# affect). The approver can't take one as an argument without changing every caller, so it travels
# beside the call: set just before asking, taken by the approver that shows it.
_preview = threading.local()


def attach_preview(png: bytes | None) -> None:
    _preview.png = png


def take_preview() -> bytes | None:
    png, _preview.png = getattr(_preview, "png", None), None
    return png


GOD_WARNING = (
    "GodMode is ON: every change, command, delete, push and download runs without asking, for this session "
    "(clicks and typing in other apps are still asked about, every time). "
    "Only use it in a project you can afford to lose or have pushed somewhere safe. Turn it off with /godmode (or /godmode off)."
)
