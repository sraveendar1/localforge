"""JSON-lines server over stdin/stdout that lets the desktop app drive the orchestrator.

Each stdin line is one JSON message from the app; each stdout line is one JSON
event to the app. Every object has a "type" key. stdout carries only protocol
JSON; everything else goes to stderr.
"""
from __future__ import annotations

import base64

import dataclasses, json, os, re, shutil, sys, threading, uuid
from pathlib import Path
from typing import IO, TYPE_CHECKING, Callable, List, Optional

if TYPE_CHECKING:
    from wednesday.hardware import HardwareProfile
from wednesday import approvals
from wednesday import __version__, brief, ollama_install, cli_transport, locks, config, delegate_target, local_transport, memory, model_advice, model_fit, project_models, provider_check, spend, task_summary, trust
from wednesday.orchestrator import Conversation, OrchestrationError, RunResult, RunStats
from wednesday import stepwise
from wednesday.orchestrator import run as run_orchestrator
from wednesday.scratchpad import Scratchpad
from wednesday.tools import ActivityHooks, Dispatcher
from wednesday.workspace import Workspace
from wednesday import usage_store

import psutil
from wednesday.hardware import detect_hardware
from wednesday.backends.ollama import OllamaBackend
from wednesday.catalog import load_catalog, recommendations

class Cancelled(Exception):
    """Raised from on_frontier to stop a run between rounds."""

def _jsonable_stats(stats) -> dict | None:
    if stats is None:
        return None
    if dataclasses.is_dataclass(stats):
        return dataclasses.asdict(stats)
    return dict(vars(stats))

MAX_IMAGE_BASE64_CHARS = 30_000_000  # ~22 MB decoded; well above any real screenshot, a guard against a mistake

def _parse_image(raw) -> dict | None:
    """The GUI's `user_message.image` field (`{"mime_type", "data"}`,
    `data` base64) validated into the shape content_blocks.user_content()
    expects, or None -- never raises, since a malformed/missing image
    should just mean "no image", not fail the whole message."""
    if not isinstance(raw, dict):
        return None
    mime_type = str(raw.get("mime_type", ""))
    data = str(raw.get("data", ""))
    if not mime_type.startswith("image/") or not data or len(data) > MAX_IMAGE_BASE64_CHARS:
        return None
    return {"mime_type": mime_type, "data": data}

def _models():
    hw = detect_hardware()
    recs = recommendations(hw)
    models = []
    for modality, entry in recs.items():
        if entry is not None:
            models.append({'modality': modality, 'model': entry.model_dump()})
    return models

def _installed():
    ollama = OllamaBackend()
    try:
        installed = ollama.list_installed()
    except Exception:
        installed = []
    return [{'model': model['name'], 'status': 'installed'} for model in installed]

def _installed_model_names(ollama: OllamaBackend) -> set[str]:
    try:
        return {m["name"] for m in ollama.list_installed()}
    except Exception:
        return set()

def _describe_active_target(modality: str, recs: dict, installed: set[str]) -> str:
    """What's actually handling `modality` right now -- names the concrete
    model even for "auto" rather than just saying the word "auto", which a
    user reported as unhelpful (they can't tell what's actually running).
    """
    if modality in delegate_target.GENERATIVE:
        return delegate_target.describe_modality(modality)
    target = delegate_target.get(modality)
    if target.kind != "auto":
        return delegate_target.describe(target)
    entry = recs.get(modality)
    if entry is None:
        return "auto -- no local model fits this machine"
    on_disk = "installed" if entry.name in installed else "not installed"
    return f"{entry.name} (auto, local, {on_disk})"

def _auth_for_typed_model(model: str) -> dict | None:
    """The auth settings to save with a model id typed in by hand (not one of
    the listed choices): local for an Ollama model, else whichever way this
    machine can reach that model's provider. None when it can't be told --
    then only the model is saved and the run treats it as explicit."""
    from wednesday import cli

    if model.startswith(local_transport.PREFIXES):
        return {config.AUTH_METHOD_ENV_VAR: config.AUTH_LOCAL, config.FRONTIER_PROVIDER_ENV_VAR: "local"}
    provider = cli._cloud_provider(model)
    if provider is None:
        return None
    env_var = config.FRONTIER_PROVIDERS.get(provider)
    if env_var and os.environ.get(env_var):
        return {config.AUTH_METHOD_ENV_VAR: config.AUTH_API_KEY, config.FRONTIER_PROVIDER_ENV_VAR: provider}
    if config.FRONTIER_CLI_AUTH.get(provider) and cli_transport.available(provider):
        return {config.AUTH_METHOD_ENV_VAR: config.AUTH_CLI_LOGIN, config.FRONTIER_PROVIDER_ENV_VAR: provider}
    return None


_SETUP_PROVIDERS = ("anthropic", "openai", "gemini")
_PROVIDER_LABELS = {"anthropic": "Anthropic (Claude)", "openai": "OpenAI (GPT)", "gemini": "Google (Gemini)"}


def _orchestrator_readiness(model: str, cli_provider: str | None) -> tuple[bool, str]:
    """Whether the orchestrator that would really run can run, and if not, why
    in plain words. The route matters: a Claude login only counts once it has
    been chosen as the way in (auth method saved), not merely because `claude`
    is installed -- otherwise the run goes to the API and fails."""
    from wednesday import cli

    if not model:
        return False, "no planning model is chosen yet"
    if model.startswith(local_transport.PREFIXES):
        name = local_transport.model_name(model)
        installed = _installed_model_names(OllamaBackend())
        if name in installed or f"{name}:latest" in installed:
            return True, ""
        return False, f"{name} isn't downloaded (or Ollama isn't running)"
    if cli_provider:
        if cli_transport.available(cli_provider):
            return True, ""
        return False, cli_transport.requirements_message(cli_provider)
    provider = cli._cloud_provider(model)
    env_var = config.FRONTIER_PROVIDERS.get(provider) if provider else None
    if provider is None:
        return True, ""  # some other LiteLLM model: can't tell, so don't get in the way
    if env_var and os.environ.get(env_var):
        return True, ""
    return False, f"{model} needs a {_PROVIDER_LABELS.get(provider, provider)} API key or login, and none is set up yet"


_PROVIDER_HOSTS = {"anthropic": "api.anthropic.com", "openai": "api.openai.com", "gemini": "generativelanguage.googleapis.com"}


def _session_check(model: str, cli_provider: str | None) -> list[dict]:
    """The self-guided "get my session working again" walk-through: one step per thing that can be wrong
    on the route the orchestrator really uses, each saying what it found and, when it can be fixed from
    the app, `fix` (signin / keys / switch / install / wait). Never raises; the sign-in step runs the CLI
    once (a trivial prompt), so this belongs on its own thread."""
    import socket

    from wednesday import cli

    steps: list[dict] = []

    def add(id_: str, label: str, state: str, detail: str = "", fix: str = "") -> None:
        steps.append({"id": id_, "label": label, "state": state, "detail": detail, "fix": fix})

    try:
        if model.startswith(local_transport.PREFIXES):
            add("route", "How the planner connects", "ok", f"{local_transport.model_name(model)}, running on this computer (no sign-in needed).")
            ready, why = _orchestrator_readiness(model, cli_provider)
            add("local", "The model is downloaded and Ollama is running", "ok" if ready else "fail", "" if ready else why, "" if ready else "switch")
            return steps
        provider = cli_provider or cli._cloud_provider(model) or ""
        label = _PROVIDER_LABELS.get(provider, provider.title() or "the provider")
        host = _PROVIDER_HOSTS.get(provider)
        if host:
            try:
                socket.create_connection((host, 443), timeout=4).close()
                add("net", f"Internet reaches {label}", "ok")
            except OSError:
                add("net", f"Internet reaches {label}", "warn", f"Couldn't reach {host}. Check your connection or VPN/proxy; the steps below may fail only because of that.")
        if cli_provider:
            spec = config.FRONTIER_CLI_AUTH[cli_provider]
            add("route", "How the planner connects", "ok", f"{model}, through your {label} login (a subscription, no API key).")
            if not cli_transport.available(cli_provider):
                add("cli", f"`{spec['command']}` is installed", "fail", cli_transport.requirements_message(cli_provider), "install")
                return steps
            add("cli", f"`{spec['command']}` is installed", "ok")
            works, why = cli_transport.probe(cli_provider)
            if works:
                add("login", f"You're signed in to {label}", "ok", "It answered a test message.")
            elif cli_transport.looks_like_limit(why):
                add("login", f"You're signed in to {label}", "warn", f"Signed in, but the account hit a usage limit: {why[:160]}. Wait for it to reset, or switch to another model.", "switch")
            elif _SIGNIN_EXPIRED.search(why) or "log in" in why.lower() or "login" in why.lower():
                add("login", f"You're signed in to {label}", "fail", "The sign-in has expired or is missing.", "signin")
            else:
                add("login", f"You're signed in to {label}", "fail", f"`{spec['command']}` didn't answer: {why[:200]}", "signin")
            return steps
        env_var = config.FRONTIER_PROVIDERS.get(provider) if provider else None
        add("route", "How the planner connects", "ok", f"{model}, through your {label} API key.")
        if env_var and not os.environ.get(env_var):
            add("key", f"A {label} API key is saved", "fail", "None is saved yet.", "keys")
        else:
            add("key", f"A {label} API key is saved", "ok", "If requests are still refused, the key may have been revoked: paste a new one.", "keys")
    except Exception as exc:  # a diagnostic must not itself fail
        add("error", "Checking", "fail", f"The check itself stopped: {str(exc)[:200]}", "switch")
    return steps


def _setup_status(model: str, cli_provider: str | None) -> dict:
    """Everything the first-run screen needs, without any secret in it."""
    ready, reason = _orchestrator_readiness(model, cli_provider)
    ollama = OllamaBackend()
    running = ollama.is_running()
    sizes = model_fit.installed_sizes() if running else None
    hardware = detect_hardware()
    providers = []
    for provider in _SETUP_PROVIDERS:
        spec = config.FRONTIER_CLI_AUTH.get(provider)
        env_var = config.FRONTIER_PROVIDERS.get(provider)
        providers.append({
            "id": provider,
            "label": _PROVIDER_LABELS[provider],
            "key_set": bool(env_var and os.environ.get(env_var)),
            "key_url": config.FRONTIER_CONSOLE_URLS.get(provider),
            "cli": {
                "command": spec["command"],
                "installed": cli_transport.available(provider),
                "install_hint": spec["install_hint"],
                "login_hint": spec["login_hint"],
                "can_install": True,  # one click: cli_install.install(provider)
            } if spec else None,
        })
    return {
        "needs_setup": not ready,
        "orchestrator": {"model": model, "ready": ready, "reason": reason},
        "providers": providers,
        "ollama": {
            "installed": running or shutil.which("ollama") is not None or ollama_install.installed(),
            "running": running,
            "install": ollama_install.plan(),
            "models": [
                {"name": name, "problem": model_fit.selection_problem(name, hardware, sizes, fetch_sizes=False)}
                for name in sorted(sizes or {})
            ],
            "suggested": _suggested_local_models(hardware, sizes),
        },
    }


DISK_WARN_MARGIN_GB = 2.0
LOGIN_TIMEOUT_SECONDS = 300
DEFERRED_REMOVAL_SECONDS = 4 * 60 * 60  # a replaced model waits this long for a running task to finish


def _auto_approve_file() -> Path:
    return config.CONFIG_DIR / "auto_approve.json"


def auto_approve_saved(root: Path) -> bool:
    """Whether Auto-approve was left on for this project. Kept in the user's own config, never in
    the project: a cloned repository must not be able to switch approvals off for you."""
    try:
        return str(Path(root).resolve()) in json.loads(_auto_approve_file().read_text())
    except (OSError, ValueError, TypeError):
        return False


def save_auto_approve(root: Path, on: bool) -> None:
    try:
        folder = str(Path(root).resolve())
        with locks.config_lock():
            try:
                folders = set(json.loads(_auto_approve_file().read_text()))
            except (OSError, ValueError, TypeError):
                folders = set()
            (folders.add if on else folders.discard)(folder)
            locks.atomic_write(_auto_approve_file(), json.dumps(sorted(folders), indent=2) + "\n")
    except Exception:  # noqa: BLE001 - not remembered is fine; it still applies to this session
        pass


class PullCancelled(Exception):
    """The person cancelled a model download from the app."""


def _setup_checks(model: str, cli_provider: str | None, root: Path) -> list[dict]:
    """A plain pass/warn/fail list for the setup review ("Check my setup"): can the planner run,
    is Ollama up, is each kind of work covered and on disk, and is there room for what's still to
    download. `state` is "ok", "warn" (works, but something will happen on first use) or "fail"
    (a task would stop). `fix` names the wizard step that resolves it. Never raises."""
    checks: list[dict] = []

    def add(id: str, label: str, state: str, detail: str, fix: str | None = None) -> None:
        checks.append({"id": id, "label": label, "state": state, "detail": detail, "fix": fix})

    add("folder", "This folder is trusted", "ok", str(root))
    try:
        ready, reason = _orchestrator_readiness(model, cli_provider)
        add("planner", "A model plans and checks the work", "ok" if ready else "fail", model if ready else reason, None if ready else "planner")
    except Exception as exc:  # noqa: BLE001
        add("planner", "A model plans and checks the work", "fail", str(exc), "planner")
    try:
        running = OllamaBackend().is_running()
        sizes = model_fit.installed_sizes() if running else None
        snapshot = _advanced_model_snapshot()
        hardware = detect_hardware()
    except Exception as exc:  # noqa: BLE001
        add("ollama", "Local models can run", "warn", f"couldn't check: {exc}")
        return checks
    names = {"coding": "Coding", "docs": "Writing & docs", "general": "General"}
    needs_local = model.startswith(local_transport.PREFIXES)
    to_download_gb = 0.0
    for m in delegate_target.MODALITIES:
        row = snapshot.get(m) or {}
        target = delegate_target.get(m)
        label = f"{names[m]} is covered"
        if target.is_cloud:
            add(f"writer-{m}", label, "ok", row.get("description", "a paid model"))
            continue
        needs_local = True
        name = target.model if target.kind == "ollama" else row.get("auto_model")
        if not name:
            add(f"writer-{m}", label, "fail", "no open-weight model fits this computer for it; pick a paid model", "writers")
            continue
        installed = sizes is not None and name in sizes
        if installed:
            why = model_fit.selection_problem(name, hardware, sizes, fetch_sizes=False)
            add(f"writer-{m}", label, "fail" if why else "ok", f"{name}: {why}" if why else f"{name} (on this computer)", "writers" if why else None)
        else:
            gb = float(row.get("disk_gb") or 0)
            to_download_gb += gb
            add(f"writer-{m}", label, "warn", f"{name} isn't downloaded yet" + (f" ({gb:.1f} GB)" if gb else "") + "; you'll be asked the first time it's needed", "writers")
    if needs_local:
        if not running and not shutil.which("ollama") and not ollama_install.installed():
            add("ollama", "Ollama (runs local models)", "fail", "isn't installed; use Install Ollama", "planner")
        elif not running:
            add("ollama", "Ollama (runs local models)", "fail", "is installed but not running; open the Ollama app")
        else:
            add("ollama", "Ollama (runs local models)", "ok", "running")
    if to_download_gb:
        free = hardware.free_disk_gb
        ok = free >= to_download_gb + DISK_WARN_MARGIN_GB
        add("disk", "Room for the downloads", "ok" if ok else "warn", f"{free:.0f} GB free, {to_download_gb:.1f} GB to download")
    return checks


MAX_UNFIT_SUGGESTIONS = 4


_ROLE_LABELS = {"coding": "Coding", "docs": "Writing & docs", "general": "General", "judge": "Checking"}


def _model_roles(name: str) -> list[str]:
    """What an open-weight model is good for, in words, for the pickers: "Planning" for a text model big
    enough to plan reliably ("Planning (small)" below `MIN_RELIABLE_BILLIONS`), then its catalog roles
    (Coding, Writing & docs, General, Checking). A model the catalog doesn't know gets "Planning" only
    when its size says so."""
    modalities = [e.modality for e in load_catalog() if e.name == name and e.runtime == "ollama"]
    billions = local_transport.parameter_billions(f"ollama/{name}")
    roles: list[str] = []
    if not modalities or any(m in ("coding", "docs", "general") for m in modalities):
        if billions is not None:
            roles.append("Planning" if billions >= local_transport.MIN_RELIABLE_BILLIONS else "Planning (small)")
    for m in modalities:
        if (label := _ROLE_LABELS.get(m)) and label not in roles:
            roles.append(label)
    return roles


def _suggested_local_models(hardware, sizes: dict[str, float] | None) -> list[dict]:
    """Open-weight models to offer on the setup screen that aren't on disk yet:
    the ones this machine can run, best first, then a few that it can't (greyed
    out, with the reason -- they can't be downloaded from the app)."""
    from wednesday.catalog import fit_problem

    if sizes is None:  # Ollama can't be asked, so nothing can be downloaded anyway
        return []
    installed = set(sizes)
    recommended = _quietly(model_advice.recommended_planner, hardware, installed)
    seen: set[str] = set()
    fit, unfit = [], []
    for entry in sorted(load_catalog(), key=lambda m: (-m.quality_tier, m.disk_gb)):
        if entry.runtime != "ollama" or entry.modality not in delegate_target.MODALITIES or entry.name in seen:
            continue
        if entry.name in installed:
            continue
        seen.add(entry.name)
        problem = fit_problem(entry, hardware, installed)
        roles = _model_roles(entry.name)
        if entry.name == recommended:
            roles = [RECOMMENDED_PLANNER, *roles]
        warning = None if problem else _quietly(model_advice.planner_warning, entry.name, hardware, installed)
        row = {"name": entry.name, "disk_gb": entry.disk_gb, "quality_tier": entry.quality_tier, "modality": entry.modality, "problem": problem, "roles": roles, "warning": warning}
        (unfit if problem else fit).append(row)
    fit.sort(key=lambda r: r["name"] != recommended)  # the recommended planner first
    return fit[:8] + unfit[:MAX_UNFIT_SUGGESTIONS]


RECOMMENDED_PLANNER = "Recommended planner"


def _quietly(fn, *args):
    """Advice is a nicety: it must never stop a list from being shown."""
    try:
        return fn(*args)
    except Exception:  # noqa: BLE001
        return None


_SIGNIN_EXPIRED = re.compile(
    r"oauth|failed to authenticate|session expired|token (?:has )?expired|not logged in|please run .{0,20}login|/login|"
    r"invalid authentication|unauthorized|\b401\b|sign.?in (?:expired|required)",
    re.I,
)


def _signin_expired(exc: Exception, cli_provider: str | None) -> bool:
    """A provider-CLI login (a subscription) that has lapsed: the fix is to sign in again, not to set anything up."""
    return bool(cli_provider) and bool(_SIGNIN_EXPIRED.search(str(exc))) and not cli_transport.looks_like_limit(str(exc))


def _friendly_failure(exc: Exception, model: str, cli_provider: str | None) -> tuple[str, bool]:
    """(message, is a set-up problem). A first task with no key or login used
    to end in LiteLLM's raw `AuthenticationError: Missing Anthropic API Key -
    A call is being made to anthropic but...`; say what to do instead."""
    if _signin_expired(exc, cli_provider):
        label = (cli_provider or "").title()
        return f"Your {label} sign-in has expired. Click “Sign in again”, finish in the browser window that opens, then send your message again.", False
    ready, reason = _orchestrator_readiness(model, cli_provider)
    if not ready and (type(exc).__name__ == "AuthenticationError" or "api key" in str(exc).lower()):
        return f"{reason}. Use “Set up” to add an API key or sign in, then send your message again.", True
    if ready and (type(exc).__name__ == "AuthenticationError" or task_summary._REJECTED_KEY.search(str(exc).lower())):
        return task_summary.rejected_key_message(str(exc)), False
    raw = f"{type(exc).__name__}: {exc}"
    text = re.sub(r"\s+", " ", str(exc) or type(exc).__name__).strip()
    plain = task_summary.explain_error(text)
    # a recognised internal message gets its plain-English sentence; anything else stays as it was
    return (raw if plain == text[:300] else plain), False


def _orchestrator_options() -> list[dict]:
    """Every orchestrator usable on this machine, for the header dropdown:
    the models already in Ollama plus each cloud provider whose API key or
    CLI login exists -- the same list `/model` shows in the terminal, so the
    two can't drift. (The dropdown used to be a fixed list that ignored both.)
    """
    from wednesday import cli  # local: cli imports this module lazily too

    options = []
    hardware, sizes = detect_hardware(), model_fit.installed_sizes()
    installed = set(sizes) if sizes is not None else None
    recommended = model_advice.recommended_planner(hardware, installed)
    for model, label, auth in cli._model_choices():
        problem = None
        provider = auth.get(config.FRONTIER_PROVIDER_ENV_VAR, "")
        via = "login" if auth.get(config.AUTH_METHOD_ENV_VAR) == config.AUTH_CLI_LOGIN else "api_key"
        if model.startswith("ollama/"):
            provider, via = "local", "local"
            group = "Local (Ollama, free)"
            problem = model_fit.selection_problem(local_transport.model_name(model), hardware, sizes, fetch_sizes=False)
        else:
            group = f"{provider.title()} ({'login' if via == 'login' else 'API key'})"
        roles = _model_roles(local_transport.model_name(model)) if provider == "local" else []
        warning = None
        if provider == "local":
            name = local_transport.model_name(model)
            if name == recommended:
                roles = [RECOMMENDED_PLANNER, *roles]
            if not problem:
                warning = _quietly(model_advice.planner_warning, name, hardware, installed)
        options.append({"id": model, "label": label, "group": group, "provider": provider, "via": via, "auth": auth, "problem": problem, "roles": roles, "warning": warning})
    return options

def _advanced_model_snapshot() -> dict:
    """Current delegate target for every modality, for the Active LLMs
    panel and the /advanced-model chat command alike."""
    installed = _installed_model_names(OllamaBackend())
    hardware = detect_hardware()
    # Automatic rows show what will really run: the same plan the running task and the wizard use.
    plan = _quietly(model_advice.automatic_plan, hardware, installed, os.environ.get(config.FRONTIER_MODEL_ENV_VAR, "")) or {"roles": {}}
    recs = recommendations(hardware, installed=installed)
    recs.update({m: next((e for e in load_catalog() if e.name == r["model"]), recs.get(m)) for m, r in plan["roles"].items()})
    snapshot = {}
    for m in delegate_target.ALL_MODALITIES:
        row = {
            "target": delegate_target.render(delegate_target.get(m)),
            "description": _describe_active_target(m, recs, installed),
        }
        entry = recs.get(m) if m not in delegate_target.GENERATIVE else None
        if entry is not None and delegate_target.get(m).kind == "auto":
            # What "auto" resolves to, so the setup screen can offer to download it.
            row.update(auto_model=entry.name, installed=entry.name in installed, disk_gb=entry.disk_gb)
        snapshot[m] = row
    return snapshot

MAX_MODELS_PER_PROVIDER = 8  # in a picker, per provider and way of signing in


def _delegate_options(modality: str) -> dict:
    """Everything the GUI's "Change" picker offers for one modality: every
    local catalog model (with its fit-relevant fields and install status,
    same shape `wednesday catalog` already shows) plus a cloud entry for
    each model of each provider that's actually usable right now -- has an
    API key set, or its CLI is on PATH.
    """
    if modality in delegate_target.GENERATIVE:
        # Image: every image model of each provider that has an API key -- for
        # Gemini, the ones that key can actually use -- with the price per
        # image where it's known. Video: nothing.
        images = []
        if modality == "image":
            for provider in config.IMAGE_MODEL_CHOICES:
                key = os.environ.get(config.FRONTIER_PROVIDERS.get(provider) or "")
                if not key:
                    continue
                for model in provider_check.image_models_for(provider, key):
                    images.append({"kind": "api", "provider": provider, "model": model, "price_usd": provider_check.image_price(model)})
            # plus a provider's own CLI login where its CLI has an image tool (Codex)
            images += [
                {"kind": "cli", "provider": provider, "model": model}
                for provider, models in config.IMAGE_CLI_CHOICES.items()
                if cli_transport.available(provider)
                for model in models
            ]
        return {"local": [], "cloud": images, "current": delegate_target.render(delegate_target.get(modality))}
    installed = _installed_model_names(OllamaBackend())
    hardware, sizes = detect_hardware(), model_fit.installed_sizes()
    planner = os.environ.get(config.FRONTIER_MODEL_ENV_VAR, "")
    auto_pick = _quietly(lambda: Dispatcher(hardware, installed=installed)._automatic_pick(modality).name)
    local = []
    for m in load_catalog():
        if m.modality != modality:
            continue
        problem = model_fit.selection_problem(m.name, hardware, sizes, fetch_sizes=False)
        local.append({
            "name": m.name, "quality_tier": m.quality_tier, "disk_gb": m.disk_gb, "installed": m.name in installed,
            # Why it can't run here (too big for memory, or a download that won't fit the disk); None if it can.
            "problem": problem,
            # It can run, but slowly here, or not alongside the other models in use.
            "warning": None if problem else _quietly(model_advice.writer_warning, modality, m.name, hardware, installed, planner),
            "recommended": m.name == auto_pick,
        })
    catalog_names = {m["name"] for m in local}
    # Installed models that aren't in the catalog (typed in earlier) can be picked too.
    local += [
        {"name": name, "quality_tier": 0, "disk_gb": round(size, 1), "installed": True,
         "problem": model_fit.selection_problem(name, hardware, sizes, fetch_sizes=False), "warning": None, "recommended": False}
        for name, size in sorted((sizes or {}).items()) if name not in catalog_names and name not in {f"{n}:latest" for n in catalog_names}
    ]
    from wednesday import cli

    cloud = []
    for provider, env_var in config.FRONTIER_PROVIDERS.items():
        if provider == "local" or not env_var or not os.environ.get(env_var):
            continue
        # Every model the provider offers (Gemini's from the key itself), not
        # just its default: "Claude orchestrates, Gemini Flash writes docs"
        # needs a choice of Gemini models.
        try:
            models = cli._provider_models(provider)
        except Exception:  # noqa: BLE001 - the curated list is the fallback
            models = list(config.FRONTIER_MODEL_CHOICES.get(provider, []))
        for model in models[:MAX_MODELS_PER_PROVIDER]:
            cloud.append({"kind": "api", "provider": provider, "model": model})
    for provider in config.FRONTIER_CLI_AUTH:
        if not cli_transport.available(provider):
            continue
        for model in config.FRONTIER_MODEL_CHOICES.get(provider, [])[:MAX_MODELS_PER_PROVIDER]:
            cloud.append({"kind": "cli", "provider": provider, "model": model})
    return {
        "local": local,
        "cloud": cloud,
        "current": delegate_target.render(delegate_target.get(modality)),
    }

def _project_goal(root: Path) -> str:
    """AGENTS.md's own "What this project is" section (see cli.py's
    `_print_project_summary`, which surfaces the same text at the start of
    a terminal session) or, before there is one, what the user first asked
    for (recorded by `_maybe_record_goal`) -- empty if neither exists."""
    try:
        return brief.project_goal(root)
    except Exception:
        return ""

def _catalog():
    """The catalog for /catalog, with what each model is for (coding, writing & docs, general, the
    decision/judge role), whether it can be the planner (a local orchestrator), whether it is
    installed, whether it fits this machine (and why not), and what this project uses it for now."""
    from wednesday.catalog import fit_problem

    catalog = load_catalog()
    hardware = detect_hardware()
    try:
        installed: set[str] | None = {m["name"] for m in OllamaBackend().list_installed()}
    except Exception:  # noqa: BLE001 - Ollama not running: say nothing about installed
        installed = None
    recs = recommendations(hardware, installed=installed or set())
    in_use: dict[str, list[str]] = {}
    for modality in delegate_target.MODALITIES:
        target = delegate_target.get(modality)
        name = target.model if target.kind == "ollama" else (recs[modality].name if target.kind == "auto" and recs.get(modality) else None)
        if name:
            in_use.setdefault(name, []).append(modality)
    planner = os.environ.get(config.FRONTIER_MODEL_ENV_VAR) or ""
    if planner.startswith(local_transport.PREFIXES):
        in_use.setdefault(local_transport.model_name(planner), []).insert(0, "planner")
    decision = (os.environ.get(config.DECISION_MODEL_ENV_VAR) or "").strip()
    if decision and decision != "auto":
        in_use.setdefault(decision, []).append("decision")
    items = []
    for entry in catalog:
        text_model = entry.modality in ("coding", "docs", "general") and entry.runtime == "ollama"
        billions = local_transport.parameter_billions(entry.name)
        can_plan = "" if not text_model else ("small" if billions is not None and billions < local_transport.MIN_RELIABLE_BILLIONS else "yes")
        problem = fit_problem(entry, hardware, installed) if entry.runtime == "ollama" else None
        items.append({
            "name": entry.name, "modality": entry.modality, "runtime": entry.runtime, "disk_gb": entry.disk_gb,
            "quality_tier": entry.quality_tier, "min_vram_gb": entry.min_vram_gb, "min_ram_gb": entry.min_ram_gb,
            "can_plan": can_plan, "installed": None if installed is None else entry.name in installed,
            "fits": problem is None, "problem": problem, "in_use": in_use.get(entry.name, []),
        })
    return items

def _doctor(model: str = "", cli_provider: str | None = None):
    checks = []
    ollama_path = shutil.which('ollama')
    checks.append({'name': 'Ollama installed', 'ok': ollama_path is not None, 'detail': ollama_path or 'Ollama not installed. Install it from https://ollama.com.'})
    if ollama_path is not None:
        running = OllamaBackend().is_running()
        checks.append({'name': 'Ollama running', 'ok': running, 'detail': 'Ollama is answering.' if running else 'Ollama is installed but not running. Start it (open the Ollama app, or `ollama serve`).'})
    if model:
        ready, reason = _orchestrator_readiness(model, cli_provider)
        checks.append({'name': 'Orchestrator', 'ok': ready, 'detail': f'{model} can run.' if ready else f'{reason}. Use Set up.'})
    for provider in _SETUP_PROVIDERS:
        env_var = config.FRONTIER_PROVIDERS.get(provider)
        key = os.environ.get(env_var or '')
        label = _PROVIDER_LABELS[provider]
        if key:
            status, detail = provider_check.check_key(provider, key)
            checks.append({'name': f'{label} API key', 'ok': status != provider_check.REJECTED, 'detail': detail if status != provider_check.OK else f'{env_var} is set and {provider} accepts it.'})
            if provider == 'gemini' and status == provider_check.OK:
                images = provider_check.gemini_image_models(key)
                checks.append({'name': 'Gemini image models', 'ok': bool(images), 'detail': f'{len(images)} available to this key: ' + ', '.join(m.removeprefix('gemini/') for m in images[:4]) if images else 'None of Google\'s image models are available to this key (image generation with Gemini needs one).'})
        spec = config.FRONTIER_CLI_AUTH.get(provider)
        if spec and cli_transport.available(provider):
            checks.append({'name': f'{spec["command"]} CLI', 'ok': True, 'detail': f'`{spec["command"]}` is installed (a login through it is used only once chosen in Set up).'})
    try:
        hardware = detect_hardware()
        checks.append({'name': 'Hardware detected', 'ok': True, 'detail': f'OS: {hardware.os} ({hardware.arch}), CPU cores: {hardware.cpu_cores}, RAM: {hardware.ram_gb} GB, Free disk: {hardware.free_disk_gb} GB.'})
    except Exception as e:
        checks.append({'name': 'Hardware detection', 'ok': False, 'detail': str(e)})
    return checks

def _hardware():
    return detect_hardware().model_dump()


def _usage_text(previous, total) -> str:
    def line(label: str, t) -> str:
        if not t:
            return f"{label}: nothing yet."
        d = _jsonable_stats(t) or {}
        local = d.get("local_tokens_generated", 0) or 0
        frontier = (d.get("frontier_prompt_tokens", 0) or 0) + (d.get("frontier_completion_tokens", 0) or 0)
        share = f"{local * 100 / (local + frontier):.0f}% written locally" if local + frontier else "no tokens yet"
        billed, plan = d.get("frontier_cost_usd", 0) or 0, d.get("subscription_cost_usd", 0) or 0
        money = f"${billed:.2f} billed" if billed else (f"~${plan:.2f} in your plan (not charged)" if plan else "no cost")
        n = d.get("tasks", 0) or 0
        return f"{label}: {n} task{'' if n == 1 else 's'} · {share} · {money}"

    return "Usage for this project\n" + line("Previous session", previous) + "\n" + line("All time", total) + "\nThis session's numbers are in the Usage and cost panel."


_hardware_cache: tuple[float, dict] | None = None
HARDWARE_CACHE_SECONDS = 30.0  # the static facts (cores, RAM, GPU) don't change; free disk barely does


def _system_stats() -> dict:
    """What the System panel shows, and it always answers: a hardware probe that
    fails (a missing tool, a locked-down machine) falls back to what psutil and
    `platform` can say, rather than leaving the panel empty. The static part is
    cached for a few seconds so the 5-second refresh doesn't re-run `sysctl` /
    `nvidia-smi` each time."""
    import platform
    import time

    global _hardware_cache
    now = time.monotonic()
    if _hardware_cache is not None and now - _hardware_cache[0] < HARDWARE_CACHE_SECONDS:
        hardware = _hardware_cache[1]
    else:
        try:
            hardware = _hardware()
        except Exception:  # noqa: BLE001 - show something rather than nothing
            try:
                free = round(shutil.disk_usage(Path.home()).free / (1024 ** 3), 1)
            except OSError:
                free = 0.0
            hardware = {
                "os": platform.system(), "arch": platform.machine(),
                "cpu_cores": psutil.cpu_count(logical=False) or psutil.cpu_count() or 1,
                "ram_gb": round(psutil.virtual_memory().total / (1024 ** 3), 1),
                "free_disk_gb": free, "gpus": [], "memory_bandwidth_gbps": None,
            }
        _hardware_cache = (now, hardware)
    try:
        cpu_percent = psutil.cpu_percent(interval=0.1)
        memory = psutil.virtual_memory()
        ram_used_gb = round(memory.used / (1024 ** 3), 1)
        ram_total_gb = round(memory.total / (1024 ** 3), 1)
    except Exception:  # noqa: BLE001
        cpu_percent, ram_used_gb, ram_total_gb = 0, 0, 0
    return {"hardware": hardware, "cpu_percent": cpu_percent, "ram_used_gb": ram_used_gb, "ram_total_gb": ram_total_gb}

# Terminal-only commands: say where each one lives in the app instead of "Unknown command".
def _connectors():
    from wednesday import connectors

    return connectors


_TERMINAL_ONLY = {
    "/goals": "The project goal is taken from the first thing you ask for and shown under Overall goal; AGENTS.md keeps a progress log. (`/goals` drafting is a terminal command.)",
    "/init": "The project goal is taken from the first thing you ask for and shown under Overall goal; AGENTS.md keeps a progress log.",
    "/tasks": "Unfinished tasks from earlier sessions are a terminal feature (`/tasks`). Here, what you send while a task runs waits in the Queue section.",
    "/setup": "Open Models → Accounts & keys… to add a key or sign in, and Change models… to choose models.",
    "/theme": "Colour themes are a terminal feature (`wednesday theme`); the app has one look.",
    "/delete": "Deleting downloaded models is a terminal command (`wednesday delete`). `/installed` lists what is on disk.",
    "/exit": "Close the window to leave. Your memory and usage are saved when the session ends.",
    "/quit": "Close the window to leave. Your memory and usage are saved when the session ends.",
}


def _unknown_command_message(cmd: str) -> str:
    hint = _TERMINAL_ONLY.get(cmd)
    return f"{cmd} isn't available in the app. {hint}" if hint else f"Unknown command: {cmd}. Type /help to see the list."


NOTE_PREFIX = "Note from the user: "

# --- plan first, and messages sent while a task runs --------------------------------
#
# Reported: with Auto-approve on, a long task ran with nothing saying what it would
# do, and a message sent meanwhile ("Lets plan first before execution") just queued
# behind it, so it could never change the work. Now (1) a task that needs changes
# first ends with a proposed plan the user approves, whatever Auto-approve says, and
# (2) a short message sent mid-run goes to the running task as a note.
_APPROVAL = re.compile(
    r"^(please\s+)?(ok(ay)?|k|yes|yep|yeah|yup|sure|approve[d]?( it| the plan)?|go|go ahead|go for it|do it|proceed|"
    r"looks good|lgtm|sounds good|that works|build it|start|start building|looks good,? go ahead|"
    r"(yes,?\s+)?(you have|i give you|i('ll| will) give you|granted|i grant( you)?)( my| the)? (write )?permissions?|"
    r"you can (go ahead|write|create|build|do it|proceed)( now)?|continue|carry on|keep going)[\s.!]*$",
    re.I,
)
# A short follow-up to work that's under way ("yes", "continue", "try a different approach", "fix
# that too"): it keeps the plan that was approved, instead of being treated as a brand-new request
# that has to be planned (and blocked) all over again. That re-blocking was the reported loop:
# "Yes" -> "I don't have write permissions" -> "I will give you write permissions" -> same again.
CONTINUE_MAX_WORDS = 8
_CHECK_AGAIN = re.compile(r"^(please\s+)?(check|test|run the (checks|tests))( it)? again[\s.!]*$", re.I)


def is_continuation(text: str) -> bool:
    words = (text or "").split()
    return bool(_APPROVAL.match(text or "")) or 0 < len(words) <= CONTINUE_MAX_WORDS
_STOP = re.compile(r"^(please\s+)?(stop|cancel|abort|halt|never ?mind)\b[\w\s,.!']{0,30}$", re.I)
_LATER = re.compile(r"^(later|after( that| this)?|next|queue( it)?|then)\b[:,]?\s*", re.I)
GOD_MAX_RECOVERIES = 3  # automatic recoveries per request in GodMode before it asks
MAX_STEER_WORDS = 40  # longer than this reads as a separate task, not a nudge
# "Can you also push the code to GitHub", "and then write the README": more work, not a nudge for the
# running task. Reported: such a message was sent to the running task as a note and never queued.
_ALSO = re.compile(r"^(please\s+|ok(ay)?,?\s+)?((can|could|would|will) you\s+)?(please\s+)?(also|and also|and then|then also|in addition|additionally)\b", re.I)
# A reply that starts like an approval but goes on ("yeah that works, but rename it"), and a mid-task
# message with words that might mean stop or later: the rules can't tell, so the Decision model is asked.
_APPROVAL_START = re.compile(r"^(please\s+)?(ok(ay)?|yes|yep|yeah|yup|sure|sounds good|looks good|lgtm|great|perfect|"
                             r"nice|go( ahead)?|do it|approved?|fine|alright|all right)\b", re.I)
_SOFT_STEER = re.compile(r"\b(stop|cancel|abort|halt|pause|hold (on|off)|instead|scrap|forget (it|that)|new task|"
                         r"separately|afterwards|after (this|that)|when you'?re done|once (this|that|it)('s| is) done)\b", re.I)


def plan_reply(text: str):
    """How a reply to a proposed plan reads: "approve" (build it as proposed) or "feedback"."""
    from wednesday import decide

    def rules():
        if _APPROVAL.match(text or ""):
            return "approve"
        if not _APPROVAL_START.match(text or "") or len((text or "").split()) > 30:
            return "feedback"
        return None  # starts like a yes but says more: ask the Decision model

    return decide.decide(
        "The user was shown a plan and replied. Should the plan be built exactly as proposed, right now?",
        {"approve": "yes: the reply agrees to the plan as it is (thanks, encouragement or permission included)",
         "feedback": "no: the reply asks for any change, adds a requirement, asks a question, or is unclear"},
        default="feedback", rules=rules, context=f"The user's reply: {text}",
    )


def midrun_decision(text: str, has_image: bool = False):
    """classify_midrun, with the Decision model for a message the rules read as a note but which has a
    word that might mean "stop" or "do this afterwards"."""
    from wednesday import decide

    kind = classify_midrun(text, has_image)
    return decide.decide(
        "A task is running and the user sent this message. What should happen with it?",
        {"note": "pass it to the running task now (a correction, a nudge, extra detail or a question about it)",
         "stop": "stop the running task",
         "queue": "it is a separate request to start after the running task finishes"},
        default="note", rules=lambda: None if (kind == "note" and _SOFT_STEER.search(text or "")) else kind,
        context=f"The user's message: {text}",
    )
STEPWISE_ENV_VAR = "WEDNESDAY_STEPWISE"  # "on" for every planner, "off" for none; default: open-weight planners
STEPWISE_TEXT = "The user approved the plan. Build it step by step."


def _add_stats(total: RunStats, more) -> None:
    """Add one step's usage and log to the whole build's."""
    if more is None:
        return
    for name in ("frontier_prompt_tokens", "frontier_completion_tokens", "frontier_cost_usd", "local_tokens_generated",
                 "delegate_tokens_generated", "delegate_cost_usd", "delegate_notional_cost_usd"):
        setattr(total, name, getattr(total, name) + (getattr(more, name, 0) or 0))
    total.frontier_via_subscription = total.frontier_via_subscription or bool(getattr(more, "frontier_via_subscription", False))
    for model, row in (getattr(more, "delegate_models", None) or {}).items():
        mine = total.delegate_models.setdefault(model, dict(row))
        if mine is not row:
            for k, v in row.items():
                if isinstance(v, (int, float)) and k in mine and not isinstance(v, bool):
                    mine[k] = mine[k] + v
    log = getattr(more, "log", None)
    if log is not None:
        total.log.steps += log.steps
        for note in log.notes:
            total.log.note(note)


APPROVED_TEXT = (
    "The user approved the plan. Build it now, exactly as proposed. Keep the plan list current with update_todos "
    "(one item per step, mark each in_progress when you start it and completed when it's done), so the user can follow along."
)
_PLAN_STEP = re.compile(r"^\s*(?:\d+[.)]|[-*•])\s+(.+?)\s*$")


def plan_steps(answer: str) -> list[dict]:
    """The numbered steps of a proposed plan, as plan-list items, so the Plan panel
    fills in the moment the plan is approved instead of waiting for the orchestrator
    to write its own list."""
    steps, in_steps = [], False
    for line in (answer or "").splitlines():
        low = line.strip().lower()
        if low.startswith("**steps"):
            in_steps = True
            continue
        if in_steps and low.startswith("**"):
            break  # Checks / Needs your decision
        if in_steps and (m := _PLAN_STEP.match(line)):
            steps.append(re.sub(r"\*\*|__|`|(?<!\w)\*|\*(?!\w)", "", stepwise._INDEPENDENT.sub("", m.group(1)).strip()))
    return [{"content": t, "status": "in_progress" if i == 0 else "pending"} for i, t in enumerate(steps[:12])]


def classify_midrun(text: str, has_image: bool = False) -> str:
    """What a message sent while a task is running means: "stop", "queue" (a separate
    task for afterwards -- said so, long, or with an image) or "note" (a nudge,
    question or correction for the task already running)."""
    t = text.strip()
    if _STOP.match(t):
        return "stop"
    if has_image or _LATER.match(t) or _ALSO.match(t) or len(t.split()) > MAX_STEER_WORDS:
        return "queue"
    return "note"


def _desktop_stop(on: bool) -> None:
    """Stop also stops desktop control before its next input (computer.STOP); a new task clears it."""
    from wednesday import computer

    (computer.STOP.set if on else computer.STOP.clear)()


def _short(text: str, limit: int = 90) -> str:
    """One line, cut at a word."""
    line = " ".join(str(text).split())
    return line if len(line) <= limit else line[:limit].rsplit(" ", 1)[0] + "…"

class StdioServer:
    def __init__(self, root: Path, frontier_model: str, cli_provider: str | None = None,
                 out: IO[str] | None = None, inp: IO[str] | None = None,
                 run_fn: Callable = run_orchestrator, auto_approve: bool = False,
                 conversation: Conversation | None = None, scratch_root: Path | None = None,
                 stream_output: bool = False, model_explicit: bool = False, mode: str = "project"):
        self.root = Path(root).resolve()
        self.frontier_model = frontier_model
        # An orchestrator named on the command line (--model) beats the
        # project's saved one, which otherwise applies once the folder is trusted.
        self._model_explicit = model_explicit
        self.cli_provider = cli_provider
        self.out = out or sys.stdout
        self.inp = inp or sys.stdin
        self.run_fn = run_fn
        self.session_id = uuid.uuid4().hex[:12]  # for usage_store, mirrors cli.py's _SessionState.id
        # --yes, or Auto-approve left on for this project last time (only for a trusted folder).
        self.auto_approve = auto_approve or (trust.is_trusted(root) and auto_approve_saved(root))
        self.always_allow: set[str] = set()
        self.stream_output = stream_output
        if scratch_root is not None:
            self.scratch_root = scratch_root
            self._scratchpad = None
        else:
            self._scratchpad = Scratchpad(self.root)
            self._scratchpad.ensure()
            self.scratch_root = self._scratchpad.root
        self.conversation = conversation if conversation is not None else Conversation(memory=memory.load(self.root), facts=memory.facts_for_prompt(self.root))
        self.mode = mode if mode in config.MODES else "project"
        self._voice_texts: set[str] = set()
        try:
            self.conversation.mode = self.mode
        except AttributeError:  # a stand-in conversation in tests
            pass
        if self.mode == "general" and self.root == config.chat_dir():
            trust.trust(self.root)  # the user's own chat folder: nothing to ask about
        # The terminal REPL asks this interactively before a session ever
        # starts (trust.py's decide()/apply_choice() were written to be
        # shared with "a native desktop front end" -- see its docstring --
        # but nothing actually called them here, so the desktop app just
        # failed outright with "run wednesday there once interactively",
        # forcing a trip to a terminal for every new folder). Here it's
        # resolved over the protocol instead: serve_forever() tells the
        # frontend once at startup, handle() answers it, and everything
        # else is a no-op until it's settled.
        self.trusted = trust.is_trusted(self.root)
        if self.trusted:
            self._adopt_project_models()
        self._write_lock = threading.Lock()
        self._ollama_lock = threading.Lock()
        self._cli_install_lock = threading.Lock()
        self._auto_setup_lock = threading.Lock()
        self._upload_lock = threading.Lock()  # one commit/push at a time
        self._pending_push: dict | None = None  # the push the user is being asked to confirm
        self._push_seq = 0
        # Another window's local model call is running: say so instead of looking frozen.
        locks.set_wait_reporter(lambda waiting, owner: self.emit("model_waiting", waiting=waiting, folder=owner.get("folder")))
        self._cancel = threading.Event()
        self._worker: threading.Thread | None = None
        self._pending: dict[str, tuple[threading.Event, list[str]]] = {}
        self._pending_lock = threading.Lock()
        self._hardware: HardwareProfile | None = None
        self._todos: list[dict] = []
        self._queue: List[tuple[str, Optional[dict]]] = []  # (text, image) pairs
        self._queue_lock = threading.Lock()  # Lock for the queue
        self._notes: list[str] = []  # New notes attribute
        self._notes_lock = threading.Lock()  # Lock for the notes attribute
        self.plan_first = True  # a task that needs changes proposes a plan first (/plan off to skip)
        self._plan_pending = False  # a plan is on screen waiting for the user

        # Add _pending_info attribute
        self._pending_info: dict[str, tuple[str, str, str]] = {}

    def emit(self, event_type: str, **fields) -> None:
        with self._write_lock:
            event = {"type": event_type, **fields}
            self.out.write(json.dumps(event, default=str) + "\n")
            self.out.flush()

    def _emit_queue(self) -> None:
        with self._queue_lock:
            items = [text for text, _ in self._queue]  # images aren't shown in the queue strip
        self.emit("queue", items=items)

    @property
    def busy(self) -> bool:
        return self._worker is not None and self._worker.is_alive()

    def _emit_settings(self) -> None:
        """The app's settings line: auto-approve, the planner, busy, streaming and GodMode."""
        self.emit("settings", auto_approve=self.auto_approve, model=self.frontier_model, busy=self.busy,
                  stream_output=self.stream_output, god_mode=approvals.god_mode(), mode=self.mode)

    def approve(self, kind, title, detail) -> bool:
        if self._cancel.is_set():
            return False
        preview = approvals.take_preview()
        # GodMode skips everything but input into other apps; deletes and pushes skip only in GodMode
        if approvals.skips_asking(kind, self.auto_approve, self.always_allow, always_ask=("delete", "push")):
            self.emit("approval_auto", kind=kind, title=title, detail=detail, god=approvals.god_mode())
            return True
        request_id = uuid.uuid4().hex
        event = threading.Event()
        holder: list[str] = ["decline"]
        with self._pending_lock:
            self._pending[request_id] = (event, holder)
            self._pending_info[request_id] = (kind, title, detail)
        extra = {"preview": "data:image/png;base64," + base64.b64encode(preview).decode()} if preview else {}
        self.emit("approval_request", id=request_id, kind=kind, title=title, detail=detail,
                  always_ok=approvals.may_always_allow(kind), **extra)
        event.wait()
        with self._pending_lock:
            self._pending.pop(request_id, None)
            self._pending_info.pop(request_id, None)
        if self._cancel.is_set():
            return False
        if holder[0] == "always":
            if approvals.may_always_allow(kind):
                self.always_allow.add(kind)
            return True
        return holder[0] == "approve"

    def _resolve(self, request_id: str, decision: str) -> bool:
        if decision not in {"approve", "allow", "yes", "decline", "deny", "no", "always", "all"}:
            self.emit("error", message=f"Unknown decision: {decision}")
            return False
        with self._pending_lock:
            entry = self._pending.get(request_id)
        if entry is None:
            self.emit("error", message=f"No pending approval for id {request_id}")
            return False
        entry[1][0] = decision
        entry[0].set()
        return True

    def _decline_all_pending(self):
        with self._pending_lock:
            for event, holder in self._pending.values():
                holder[0] = "decline"
                event.set()

    def _on_frontier(self, round_number: int) -> None:
        # run() calls this before every round, so raising here is how a cancel
        # stops it between rounds.
        if self._cancel.is_set():
            raise Cancelled()
        self.emit("frontier_round", round=round_number)

    def _hooks(self) -> ActivityHooks:
        return ActivityHooks(
            on_frontier=self._on_frontier,
            on_delegate=lambda modality, entry: self.emit("delegate_started", modality=modality, model=entry.name, runtime=entry.runtime, provider=entry.provider),
            on_token=lambda text: self.emit("delegate_token", text=text),
            on_done=lambda modality, entry, tokens, seconds: self.emit("delegate_finished", modality=modality, model=entry.name, runtime=entry.runtime, tokens=tokens, seconds=round(seconds, 2)),
            on_pull=lambda model, event: self.emit("model_pull", model=model, progress=event),
            on_tool=lambda name, summary: self.emit("tool_call_started", name=name, summary=summary),
            on_tool_result=lambda name, result: self.emit("tool_call_finished", name=name, result=result),
            on_todos=self._on_todos,
            on_answer_text=lambda text: self.emit("text_delta", text=text),
            poll_notes=self._poll_notes,
        )

    def _poll_notes(self) -> list[str]:
        """Notes sent while the task runs, handed to it before its next step."""
        with self._notes_lock:
            notes = self._notes.copy()
            self._notes.clear()
        for note in notes:
            self.emit("note_delivered", note=note)
        if notes and getattr(self, "_build_notes", None) is not None:
            self._build_notes.extend(notes)  # a step-by-step build passes them on to every later step
        return notes

    def _run_turn(self, text: str, image: dict | None = None) -> None:
        with self._notes_lock:
            notes = self._notes.copy()
            self._notes.clear()
        for note in notes:
            self.emit("note_delivered", note=note)  # handed to this task instead
        if notes:
            text = "\n".join([NOTE_PREFIX + note for note in notes]) + "\n" + text
        self._carried_notes = list(notes)  # a resumed step-by-step build doesn't read `text`: it gets them this way
        spoken = any(t in text for t in self._voice_texts)
        self._voice_texts.clear()
        try:
            self.conversation.voice = spoken
        except AttributeError:  # a stand-in conversation in tests
            pass
        workspace = Workspace(self.root, approver=self.approve, scratch=self.scratch_root)
        try:
            if not self.frontier_model:
                self.emit("error", message="Choose your paid model first: it plans the work. Use “Set up”.", setup_needed=True)
                self._emit_setup_status()
                return
            general = self.mode == "general"  # a plain assistant: no plan step, no project checks
            extra = {"plan_gate": True} if not general and (self.plan_first or self._local_planner()) else {}
            build = getattr(self, "_stepwise", None)
            self._stepwise = None
            fixing, self._fixing = getattr(self, "_fixing", False), False
            if fixing:
                stats = RunStats()
                result = RunResult(answer=self._verify_and_fix("Checked again.", stats, workspace, force=True), stats=stats)
            elif build is not None:
                result = self._build_stepwise(build[0], workspace, start_at=build[1], done=build[2])
            else:
                result = self.run_fn(text, self.frontier_model, cli_provider=self.cli_provider, hooks=self._hooks(), conversation=self.conversation, workspace=workspace, image=image, **extra)
                if not general and text == APPROVED_TEXT and not getattr(result.stats, "plan_pending", False):
                    result = RunResult(answer=self._verify_and_fix(result.answer, result.stats, workspace), stats=result.stats)
            plan_pending = bool(getattr(result.stats, "plan_pending", False))
            # Auto-approve covers the plan too (reported: "auto approve is not being honored, it is asking
            # everything"): the plan is still shown first, then the work goes ahead without waiting.
            auto_plan = plan_pending and (self.auto_approve or approvals.god_mode())
            self._plan_pending = plan_pending
            if plan_pending:
                self._plan_answer = result.answer
            # The approval stays until a new request arrives (see is_continuation): a follow-up such as
            # "yes" or "try another way" carries on with the approved plan.
            self.emit("run_finished", answer=result.answer, stats=_jsonable_stats(result.stats), plan_pending=plan_pending and not auto_plan)
            if auto_plan:
                self._auto_plan_next = True
            summary = self._emit_summary(result.stats, "completed")
            self._record_usage(result.stats)
            # Off the worker, so a pending approval for the AGENTS.md change never holds up the next
            # queued task: it just waits in the approval list until it's answered.
            self._brief_thread = threading.Thread(target=self._after_task, args=(workspace, text, summary, result.answer, plan_pending), daemon=True)
            self._brief_thread.start()
        except Cancelled as exc:
            self.emit("run_cancelled")
            self._emit_summary(getattr(exc, "stats", None), "stopped")
        except OrchestrationError as exc:
            self.emit("error", message=str(exc), stats=_jsonable_stats(getattr(exc, "stats", None)))
            self._attention("stopped", "The task stopped before it was finished", str(exc).split(" Nothing was lost")[0],
                            "", [{"label": "Continue", "message": "continue"}])
            self._emit_summary(getattr(exc, "stats", None), "stopped", str(exc))
            self._record_usage(getattr(exc, "stats", None))
        except Exception as exc:
            message, needs_setup = _friendly_failure(exc, self.frontier_model, self.cli_provider)
            self.emit("error", message=message, detail=f"{type(exc).__name__}: {exc}", setup_needed=needs_setup)
            if _signin_expired(exc, self.cli_provider):
                self.emit("signin_needed", provider=self.cli_provider)
            self._emit_summary(getattr(exc, "stats", None), "failed", message)
            self._record_usage(getattr(exc, "stats", None))
            if needs_setup:
                self._emit_setup_status()
            elif approvals.god_mode() and not _signin_expired(exc, self.cli_provider):
                self._god_recover("failed", "The task failed", message, f"{type(exc).__name__}: {exc}",
                                  [{"label": "Continue", "message": "continue"}])
        finally:
            if self._god_continue():
                self._auto_plan_next = False
            elif getattr(self, "_auto_plan_next", False) and (self.auto_approve or approvals.god_mode()) and self._plan_pending and not self._cancel.is_set():
                self._auto_plan_next = False
                self.emit("approval_auto", kind="plan", title="the plan (Auto-approve is on; say “stop” to stop it)", detail="")
                self._approve_plan()
            else:
                self._auto_plan_next = False
                self._start_next_queued()
                brief_thread = getattr(self, "_brief_thread", None)
                if not (brief_thread is not None and brief_thread.is_alive()):
                    self._settle_models()  # otherwise the follow-up work settles them when it ends

    def _emit_summary(self, stats, outcome: str, error: str | None = None) -> dict | None:
        """What the task did and what went wrong, after every task -- the same
        summary the terminal prints. A plain question answered with no tools
        used has nothing to list, so a completed task with no steps sends none;
        a failure or stop always does. Never allowed to fail the task."""
        try:
            summary = task_summary.build(getattr(stats, "log", None), outcome, error)
            if outcome == "completed" and task_summary.is_empty(summary):
                return summary
            self.emit("task_summary", summary=summary)
            return summary
        except Exception:  # noqa: BLE001, S110 - a nicety after the fact; the run itself already ended
            return None

    # --- the project goal and its progress log (AGENTS.md) ---------------------------

    def _maybe_record_goal(self, text: str) -> None:
        """The first real request in a project becomes its goal: kept in the project's
        Wednesday folder straight away (shown in Overall goal), and added to AGENTS.md
        with the first finished task that changes something."""
        if self.mode == "general":
            return  # a chat has no project goal
        try:
            if brief.worth_recording_as_goal(text) and not text.lstrip().startswith(NOTE_PREFIX):
                self._requests = (getattr(self, "_requests", []) + [text])[-8:]
            if brief.record_goal(self.root, text):
                self.handle_memory_command("")
                self._refine_goal_later()
        except Exception:  # noqa: BLE001 - never in the way of the message itself
            pass

    def _local_dispatcher(self):
        """A dispatcher for local-only bookkeeping (no hooks, so nothing shows in the chat). Never pulls a model."""
        return Dispatcher(detect_hardware(), installed=_installed_model_names(OllamaBackend()))

    def _refine_goal_later(self) -> None:
        """Restate the recorded request as a goal in plain words, off the reader thread."""
        def work():
            try:
                if brief.refine_goal(self.root, self._local_dispatcher()):
                    self.handle_memory_command("")
            except Exception:  # noqa: BLE001, S110 - best-effort
                pass
        self._goal_thread = threading.Thread(target=work, daemon=True)
        self._goal_thread.start()

    def _after_task(self, workspace, task: str, summary: dict | None, answer: str, plan_pending: bool) -> None:
        try:
            self._after_task_inner(workspace, task, summary, answer, plan_pending)
        finally:
            self._maybe_auto_upload(task, summary, plan_pending)
            self._settle_models()

    def _settle_models(self) -> None:
        """When nothing is running or queued, the local models go back to sleep after a short
        grace (WEDNESDAY_IDLE_UNLOAD, default 3m) instead of holding memory for 30 minutes. A
        new task within the grace still finds them loaded. Never raises."""
        try:
            worker = getattr(self, "_worker", None)
            if (worker is not None and worker.is_alive() and worker is not threading.current_thread()) or self._queue or self._plan_pending:
                return
            from wednesday.backends import ollama as _ollama
            _ollama.release_models()
        except Exception:  # noqa: BLE001, S110 - freeing memory is best-effort
            pass

    def _maybe_auto_upload(self, task: str, summary: dict | None, plan_pending: bool) -> None:
        """With "offer to upload after each task" on for this project, a finished task that changed files
        brings up the push review (message: the request). Nothing is pushed until the user confirms."""
        from wednesday import connectors
        try:
            if plan_pending or not (summary or {}).get("files") or not connectors.auto_upload(self.root):
                return
        except Exception:
            return
        self._connector_upload(task, True)

    def _after_task_inner(self, workspace, task: str, summary: dict | None, answer: str, plan_pending: bool) -> None:
        """Keep what the panels show true after a finished task: open items it completed move to
        Completed items, and the goal follows the project when its direction changed (both by the
        local keeper, best-effort, never a paid model). Then the AGENTS.md progress line."""
        if self.mode == "general":
            return  # no project goal, open items or AGENTS.md in a chat
        # Only a task that did something is worth a local model's time afterwards (reported: "once
        # the task is finished the open-weight models are still running to confirm things"). A
        # question answered or a file read changes neither the open items nor the goal.
        did_work = bool((summary or {}).get("files")) or any(t.get("status") == "completed" for t in self._todos)
        if not plan_pending and did_work:
            try:
                dispatcher = self._local_dispatcher()
                done_steps = [t.get("content", "") for t in self._todos if t.get("status") == "completed"]
                moved = memory.reconcile_open_items(self.root, task, answer, done_steps, dispatcher)
                if not brief.goal_is_refined(self.root):
                    brief.refine_goal(self.root, dispatcher)
                # The goal only moves with a new request of substance, not a fix or a chore.
                evolved = brief.worth_recording_as_goal(task) and brief.evolve_goal(self.root, dispatcher, getattr(self, "_requests", []) or [task], answer)
                if moved or evolved:
                    self.handle_memory_command("")
            except Exception:  # noqa: BLE001, S110 - bookkeeping; the task itself already finished
                pass
        self._update_agents_md(workspace, task, summary)

    def _update_agents_md(self, workspace, task: str, summary: dict | None) -> None:
        """After a task that changed something, add one line to AGENTS.md's Progress log
        (and the goal section, if AGENTS.md has none yet). It goes through the normal
        write approval -- the user sees the diff, and "always" covers later ones -- and a
        decline is respected for the rest of the session. Never fails the task."""
        if not summary or not summary.get("files") or getattr(self, "_agents_md_declined", False):
            return
        try:
            path = brief.brief_path(self.root)
            current = path.read_text(errors="replace") if path.is_file() else ""
            new = brief.with_goal(current, brief.recorded_goal(self.root))
            existing_goal = brief.section(current, (brief.GOAL_SECTION.lower(),))
            stale = bool(existing_goal) and not brief.looks_like_goal(existing_goal)  # an old version wrote a question there
            if (brief.goal_was_evolved(self.root) or stale) and existing_goal != brief.shown_goal(self.root):
                new = brief.with_goal_replaced(new, brief.shown_goal(self.root))  # the goal moved: so does AGENTS.md's summary of it
            new = brief.with_progress(new, brief.progress_line(task, summary["files"]))
            if new.strip() == current.strip():
                return
            result = workspace.write_file(brief.BRIEF_FILE, new)
            if result.startswith("The user declined"):
                self._agents_md_declined = True
                return
            self.handle_memory_command("")
        except Exception:  # noqa: BLE001, S110 - bookkeeping after the fact
            pass

    def _record_usage(self, stats) -> None:
        """Mirrors cli.py's _record_usage: keep this task in the project's
        usage history so /usage still shows it after the session ends. This
        was missing entirely from the desktop backend -- the GUI never
        wrote to usage.json at all, so its tasks never contributed to a
        project's previous-session/all-time totals.

        Catches broadly, not just OSError: this is a nice-to-have (the
        task itself already succeeded or already failed by the time this
        runs), and it must never turn an otherwise-successful run into a
        surfaced "error" event just because usage bookkeeping hit an edge
        case -- e.g. a stats object missing a field `Totals.add()` reads.
        """
        if stats is None:
            return
        try:
            usage_store.record(self.root, self.session_id, self.frontier_model, stats)
        except Exception:
            pass

    def _on_todos(self, todos: list[dict]) -> None:
        self._todos = list(todos)
        self.emit("todos_updated", todos=self._todos)

    def _start_next_queued(self) -> None:
        if self._plan_pending:
            return  # what's queued waits until the plan is approved or changed
        with self._queue_lock:
            if not self._queue:
                return
            next_text, next_image = self._queue.pop(0)
        self._emit_queue()
        self._cancel.clear()
        _desktop_stop(False)
        self.emit("run_started", text=next_text)
        self._worker = threading.Thread(target=self._run_turn, args=(next_text, next_image), daemon=True)
        self._worker.start()

    def _begin_run(self, text: str, image: dict | None = None) -> None:
        self._cancel.clear()
        _desktop_stop(False)
        self.emit("run_started", text=text)
        self._worker = threading.Thread(target=self._run_turn, args=(text, image), daemon=True)
        self._worker.start()

    def _set_plan_approved(self, value: bool) -> None:
        if hasattr(self.conversation, "plan_approved"):
            self.conversation.plan_approved = value

    def _approve_plan(self) -> None:
        self._plan_pending = False
        self._set_plan_approved(True)
        self.emit("plan_approved")
        plan = getattr(self, "_plan_answer", "")
        if steps := plan_steps(plan):
            self._on_todos(steps)  # the Plan panel shows the approved steps straight away
        if self._stepwise_wanted(plan):
            # An open-weight planner builds the plan one step at a time, each with a small fresh
            # context (stepwise.py), instead of one long run that grows slower and loses the thread.
            self._stepwise = (plan, 1, [])
            self._begin_run(STEPWISE_TEXT)
            return
        self._begin_run(APPROVED_TEXT)

    def _side_run(self, task_text: str, workspace, parallel: bool = False) -> RunResult:
        """One focused run with a fresh, small conversation (the project's snapshot, brief, facts and memory,
        no history): a plan step, or a fix after failed checks. Its own sub-plan doesn't replace the Plan
        panel, and its answer is reported by the caller as one line."""
        base = self.conversation
        conv = Conversation(project_snapshot=base.project_snapshot, brief=base.brief, facts=base.facts,
                            memory=base.memory, plan_approved=True)
        hooks = self._hooks()
        hooks.on_todos = None
        hooks.on_answer_text = None
        if parallel:
            hooks.on_token = None  # two writers' streams interleaved would be unreadable
        return self.run_fn(task_text, self.frontier_model, cli_provider=self.cli_provider, hooks=hooks,
                           conversation=conv, workspace=workspace, plan_gate=False)

    def _attention(self, kind: str, title: str, detail: str, output: str = "", actions: list[dict] | None = None) -> None:
        """Something needs the user: what failed, the evidence, and one-click ways to carry on (asked for:
        "if it fails, I need a clear indication of what the failure was, so the model can resume or get
        user input"). Each action is just a message sent as if typed, so typing works the same way."""
        if actions and approvals.god_mode() and self._god_recover(kind, title, detail, output, actions):
            return  # GodMode: no card to wait on, it diagnoses and carries on by itself
        self.emit("attention", kind=kind, title=title, detail=detail, output=output, actions=actions or [])

    def _god_recover(self, kind: str, title: str, detail: str, output: str, actions: list[dict]) -> bool:
        """GodMode never stops to wait on a failure (reported: "even in god mode if there is a failure it is not
        picking up"; asked for: "self aware of its state, perform the fix and move on"). The way forward a card
        would offer is taken by itself -- the action marked `auto`, else the first -- and the planner gets a note
        saying exactly what failed, so the next attempt starts from the cause rather than from scratch. At most
        GOD_MAX_RECOVERIES per request, so a failure that can't be fixed ends with the card instead of a loop."""
        used = getattr(self, "_god_recoveries", 0)
        if used >= GOD_MAX_RECOVERIES or self._cancel.is_set():
            if used:
                self.emit("system_text", text=f"GodMode tried {used} automatic recoveries; this needs you now.")
            return False
        action = next((a for a in actions if a.get("auto")), actions[0])
        self._god_recoveries = used + 1
        state = (f"Wednesday (GodMode, automatic recovery {used + 1} of {GOD_MAX_RECOVERIES}): {title}. {detail}"
                 + (f"\nWhat failed (the end):\n{output[-1500:]}" if output else "")
                 + "\nFind out why with read-only steps first, fix it or reach the same result another way, "
                   "then carry on with the original request. Don't stop to ask unless only the user can fix it.")
        with self._notes_lock:
            self._notes.append(state)
        self._god_next = action["message"]
        self.emit("system_text", text=f"⚡ GodMode: {title}. Carrying on by itself ({action['label']}, "
                                      f"recovery {used + 1} of {GOD_MAX_RECOVERIES})…")
        return True

    def _god_continue(self) -> bool:
        """Called as a task ends: send GodMode's recovery as if typed, once the worker has finished."""
        message = getattr(self, "_god_next", None)
        self._god_next = None
        if not message or self._cancel.is_set() or not approvals.god_mode():
            return False
        worker = self._worker

        def send() -> None:
            if worker is not None:
                worker.join()
            self.handle({"type": "user_message", "text": message, "_god": True})

        threading.Thread(target=send, daemon=True).start()
        return True

    def _verify_and_fix(self, answer: str, stats, workspace, force: bool = False) -> str:
        """The loop that makes "done" mean done (asked for: "loop engineering to ensure that the tasks are
        completed"). After a build that changed files, Wednesday runs the project's own tests itself
        (checks.detect: e.g. `cd app && uv run pytest -q`), and while they fail it sends the failure to a
        focused fix run and checks again, up to checks.MAX_FIX_ROUNDS times. A check that can't run at all
        (a missing tool) isn't "fixed" by changing code: that is said plainly instead. Returns the answer
        with the outcome added; never raises (a stop request ends it)."""
        from wednesday import checks

        command = checks.detect(self.root)
        changed = task_summary.build(getattr(stats, "log", None), "completed").get("files") if stats is not None else None
        if not command or not (changed or force):
            return answer
        self._verify_resume = False
        note = ""
        for round_number in range(checks.MAX_FIX_ROUNDS + 1):
            if self._cancel.is_set():
                note = "Stopped before the checks finished."
                break
            self.emit("system_text", text=f"Checking the work: `{command}`")
            try:
                output = workspace.run_command(command)
            except Exception as exc:  # noqa: BLE001 - reported, never fatal
                output = f"exit code 127\n{exc}"
            kind = checks.failure_kind(output)
            if kind == "passed":
                note = f"✓ Checked: `{command}` passes" + (f" (after {round_number} fix round{'s' if round_number != 1 else ''})." if round_number else ".")
                break
            if kind == "declined":
                note = f"Not checked: you declined `{command}`."
                break
            if kind == "cant_run":
                first = next((l for l in output.splitlines()[1:] if l.strip()), output.splitlines()[0] if output else "")
                note = (f"⚠ Not verified: `{command}` couldn't run here ({first.strip()[:200]}). The code wasn't checked; "
                        "install the project's test tools (for example `uv sync --extra dev`) and ask me to run the checks.")
                self._verify_resume = True
                self._attention("checks_cant_run", "The work wasn't checked: the tests couldn't run",
                                f"`{command}` couldn't start on this computer, so nothing confirms the changes work. Usually a "
                                "tool or the project's test dependencies aren't installed.",
                                checks.tail(output, 1500),
                                [{"label": "Run the checks again", "message": "check again"},
                                 {"label": "Install what's missing, then check", "auto": True, "message": "Install the project's test dependencies, then run its tests and fix anything that fails."}])
                break
            if round_number == checks.MAX_FIX_ROUNDS:
                note = (f"✕ `{command}` still fails after {checks.MAX_FIX_ROUNDS} fix rounds. The last output:\n```\n"
                        + checks.tail(output, 1200) + "\n```\nSay \"continue\" to keep fixing, or tell me what to change.")
                self._verify_resume = True
                self._attention("checks_failed", f"The tests still fail after {checks.MAX_FIX_ROUNDS} fix rounds",
                                f"`{command}` fails. The output below says what broke. Keep fixing, or tell me what to change "
                                "(for example which behaviour is right).",
                                checks.tail(output, 2500),
                                [{"label": "Keep fixing", "message": "continue"}])
                break
            self.emit("system_text", text=f"✕ The checks failed. Fixing it (round {round_number + 1} of {checks.MAX_FIX_ROUNDS})…")
            task = (f"The project's checks failed after the latest changes.\nCommand: {command}\nOutput (the end):\n"
                    f"{checks.tail(output)}\n\nFind the cause and fix the code (delegate_coding_task with a path writes a file; "
                    "read the failing test and the code it tests first). Don't change a test just to make it pass unless "
                    "the test itself is wrong. Then reply with final_answer: what you changed.")
            try:
                fix = self._side_run(task, workspace)
            except Cancelled:
                raise
            except Exception as exc:  # noqa: BLE001 - one failed fix round is reported, not fatal
                note = f"✕ The checks fail and the fix attempt stopped: {exc}"
                break
            _add_stats(stats, getattr(fix, "stats", None))
        return answer + ("\n\n" + note if note else "")  # said once, in the answer (not also as its own line)

    def _local_planner(self) -> bool:
        return bool(self.frontier_model) and self.frontier_model.startswith(local_transport.PREFIXES)

    def _stepwise_wanted(self, plan: str) -> bool:
        mode = os.environ.get(STEPWISE_ENV_VAR, "").strip().lower()
        if mode in ("off", "0", "no"):
            return False
        wanted = mode in ("on", "always", "1", "yes") or self._local_planner()
        return wanted and len(stepwise.parse(plan)) >= stepwise.MIN_STEPS

    def _build_stepwise(self, plan: str, workspace, start_at: int = 1, done: list | None = None) -> RunResult:
        """Build an approved plan step by step (stepwise.run_plan): each step is its own short run with a
        fresh conversation (the plan, what's done, this step), independent steps side by side. The
        Plan panel follows each step; the main conversation gets one summary of the whole build, so a
        follow-up ("continue", "fix step 3") knows what happened. A step that still fails after one
        retry stops the build, and "continue" resumes from it."""
        base = self.conversation
        total = RunStats()
        steps = stepwise.parse(plan)
        todos = {s.number: {"content": s.title, "status": "completed" if s.number < start_at else "pending"} for s in steps}
        todos_lock = threading.Lock()

        def show(step, state, text) -> None:
            with todos_lock:
                todos[step.number]["status"] = "completed" if state == "completed" else ("pending" if state == "failed" else "in_progress")
                self._on_todos([todos[n] for n in sorted(todos)])
            # The Plan panel shows each step's progress, so the chat only gets a retry and the outcome, one
            # short line each (reported: "the output is repeated and is very long").
            if state == "in_progress" and text:
                self.emit("system_text", text=f"Step {step.number} of {len(steps)}: {text}")
            elif state == "completed":
                self.emit("system_text", text=f"✓ Step {step.number} of {len(steps)}: {_short(step.title)}")
            elif state == "failed":
                self.emit("system_text", text=f"✕ Step {step.number} didn't work: {text}")

        self._build_notes, self._carried_notes = list(getattr(self, "_carried_notes", None) or []), []

        def run_step(step, task_text, parallel) -> RunResult:
            if self._cancel.is_set():
                raise Cancelled("Stopped.")
            self._poll_notes()  # notes sent between steps; each step starts a fresh conversation
            if self._build_notes:
                task_text += ("\n\nThe user said this while the build was running; follow it wherever it applies "
                              "to this step:\n" + "\n".join(f"- {n}" for n in self._build_notes))
            result = self._side_run(task_text, workspace, parallel)
            _add_stats(total, getattr(result, "stats", None))
            return result

        try:
            results, left = stepwise.run_plan(plan, run_step, show, is_cancel=lambda e: isinstance(e, Cancelled), root=workspace.root,
                                              start_at=start_at, done=done)
            self._build_notes = None
        except BaseException as exc:
            self._build_notes = None
            if not getattr(exc, "stats", None):
                try:
                    exc.stats = total
                except AttributeError:
                    pass
            raise
        finished = (done or []) + [r for r in results if r.ok]
        failed = next((r for r in results if not r.ok), None)
        lines = [f"✓ {r.step.number}. {r.step.title} — {r.summary}" for r in finished]
        if failed is None:
            answer = f"Built the plan: all {len(steps)} steps are done.\n\n" + "\n".join(lines)
            self._stepwise_resume = None
            shown = self._verify_and_fix(f"Built the plan: all {len(steps)} steps are done.", total, workspace)
            check = shown.partition("\n\n")[2]  # the checks' outcome, if they ran
            answer += "\n\n" + check if check else ""
        else:
            lines.append(f"✕ {failed.step.number}. {failed.step.title} — {failed.error}")
            lines += [f"○ {s.number}. {s.title} (not started)" for s in left]
            tried = "\n".join(f"{i}. {t[:300]}" for i, t in enumerate(failed.tried, 1))
            if failed.needs_user:
                head = f"Step {failed.step.number} of {len(steps)} needs something from you: {failed.needs_user}"
                card = (f"“{failed.step.title}” can't go on until you do this: {failed.needs_user}\n"
                        "Then press Continue and it picks up at this step; nothing after it was started.")
            else:
                head = (f"Stopped at step {failed.step.number} of {len(steps)}: it failed {failed.attempts} times, including "
                        "rounds where it looked for the cause and tried a different way each time.")
                card = (f"“{failed.step.title}” still failed after {failed.attempts} tries, including a diagnosis and a "
                        "different approach each time (listed below). Nothing was built on top of it. Continue tries again "
                        "from what was learned; or tell me what to do differently.")
            shown = head + " Say \"continue\" to pick up at it, or tell me what to change."  # the card has the details
            answer = (shown + "\n\n" + ("What was tried:\n" + tried + "\n\n" if tried else "") + "\n".join(lines))
            self._stepwise_resume = (plan, failed.step.number, finished)
            self._attention("step_failed", f"Step {failed.step.number} of {len(steps)} couldn't be finished",
                            card, tried or failed.error,
                            [{"label": f"Continue at step {failed.step.number}", "message": "continue"},
                             {"label": "Skip it and go on", "message": f"Skip step {failed.step.number} and build the rest of the plan."}])
        if base.messages:
            base.messages.append({"role": "user", "content": STEPWISE_TEXT})
            base.messages.append({"role": "assistant", "content": answer})  # the full account, for follow-ups
        return RunResult(answer=shown, stats=total)  # what the person reads: short; steps are in the Plan panel and summary

    def _handle_midrun_message(self, text: str, image: dict | None) -> None:
        """A message sent while a task runs. A nudge or question reaches the running
        task before its next step (it used to just sit in the queue); "stop" stops;
        a separate-looking task waits its turn."""
        kind = classify_midrun(text, has_image=image is not None)
        if kind == "note" and _SOFT_STEER.search(text):
            # Might mean stop or later: let the Decision model read it, off the reader thread.
            def decided() -> None:
                verdict = midrun_decision(text, has_image=image is not None)
                if verdict.source == "model" and verdict.choice != "note":
                    self.emit("system_text", text=f"Read that as {'stop' if verdict.choice == 'stop' else 'a new task for afterwards'} "
                                                  f"(Decision model {verdict.model}).")
                self._act_on_midrun(verdict.choice, text, image)

            threading.Thread(target=decided, daemon=True).start()
            return
        self._act_on_midrun(kind, text, image)

    def _act_on_midrun(self, kind: str, text: str, image: dict | None) -> None:
        if kind == "stop":
            self.handle_stop_command(say=True)
        elif kind == "queue":
            self._maybe_record_goal(text)
            with self._queue_lock:
                self._queue.append((_LATER.sub("", text, count=1).strip() or text, image))
            self._emit_queue()
        else:
            self._send_note(text)

    def _send_note(self, text: str) -> None:
        with self._notes_lock:
            self._notes.append(text)
        self.emit("note_added", note=text)
        self.emit("system_text", text="Sent to the running task: it will see this before its next step.")

    def _queue_to_note(self, index) -> None:
        """Turn a queued message into a note for the task that's running now."""
        try:
            i = int(index)
        except (TypeError, ValueError):
            return
        with self._queue_lock:
            if not 0 <= i < len(self._queue):
                return
            text, image = self._queue.pop(i)
        self._emit_queue()
        if self.busy:
            self._send_note(text)
        else:
            self._begin_run(text, image)

    def handle(self, message: dict) -> bool:
        message_type = message.get("type")
        if message_type == "shutdown":
            return False
        if message_type == "trust_response":
            decision = "yes" if message.get("trust") else "no"
            self.trusted = trust.apply_choice(self.root, decision)
            self.emit("trust_result", trusted=self.trusted, folder=str(self.root))
            if self.trusted:
                # Only now may this folder's saved models apply (see project_models.py).
                self._adopt_project_models()
                self._announce_replacements()
                self._emit_settings()
                self._emit_advanced_model()
            # "No" ends the session, same as the terminal prompt.
            return self.trusted
        if not self.trusted:
            self.emit("trust_required", folder=str(self.root))
            return True
        if message_type == "user_message":
            text = str(message.get("text", "")).strip()
            if not message.get("_god") and not text.startswith("/"):
                self._god_recoveries = 0  # a request from the user: GodMode's recovery budget starts again
            image = _parse_image(message.get("image"))
            if message.get("voice") and text:
                self._voice_texts.add(text)  # spoken in listen mode: its run gets orchestrator.VOICE_NOTE
            if not text:
                self.emit("error", message="Empty message.")
            elif text.startswith("/") and len(text) > 1:
                cmd, arg = text.split(" ", 1) if " " in text else (text, "")
                cmd = cmd.lower()
                if cmd == "/memory":
                    self.handle_memory_command(arg, say=True)
                elif cmd == "/scratch":
                    self.handle_scratch_command(arg, say=True)
                elif cmd == "/queue":
                    self.handle_queue_command(arg, say=True)
                elif cmd == "/stop":
                    self.handle_stop_command(say=True)
                elif cmd == "/clear" or cmd == "/new":
                    self.handle_clear_command()
                elif cmd == "/usage":
                    self.handle_usage_command(arg, say=True)
                elif cmd == "/models" or cmd == "/installed" or cmd == "/catalog" or cmd == "/doctor" or cmd == "/scan":
                    self.handle_catalog_command(cmd, say=True)
                elif cmd == "/model":
                    self.handle_model_command(arg)
                elif cmd == "/budget":
                    self.handle_budget_command(arg)
                elif cmd == "/upgrade":
                    self.handle_upgrade_command(arg)
                elif cmd == "/advanced-model":
                    self.handle_advanced_model_command(arg)
                elif cmd == "/auto":
                    self.handle_auto_command(arg)
                elif cmd == "/run":
                    self.handle_run_command(arg)
                elif cmd == "/help":
                    self.handle_help_command(arg)
                elif cmd == "/compact":
                    self.handle_compact_command()
                elif cmd == "/summary":
                    self.handle_summary_command()
                elif cmd == "/tell":
                    self.handle_tell_command(arg)
                elif cmd == "/btw":
                    self.handle_btw_command(arg)
                elif cmd == "/why":
                    self.handle_why_command()
                elif cmd == "/stream":
                    self.handle_stream_command(arg)
                elif cmd == "/plan":
                    self.handle_plan_command(arg)
                elif cmd == "/branch":
                    threading.Thread(target=self._start_branch, args=(arg.strip(),), daemon=True).start()
                elif cmd == "/godmode":
                    self.handle_godmode_command(arg)
                elif cmd == "/control":
                    self.handle_control_command(arg)
                elif cmd == "/listen":
                    self.handle_listen_command(arg)
                elif cmd == "/mode":
                    self.handle_mode_command(arg)
                elif cmd in ("/push", "/commit"):
                    self.handle_push_command(arg)
                elif cmd == "/pull":
                    threading.Thread(target=self._git_pull, args=(arg.strip().lower() == "merge",), daemon=True).start()
                else:
                    self.emit("error", message=_unknown_command_message(cmd))
            elif image is None and _connectors().wants_upload(text):
                # "commit and push" goes straight to the GitHub connector: no paid model involved.
                self.handle_push_command(_connectors().message_from(text))
            elif self.busy:
                self._handle_midrun_message(text, image)
            else:
                self._maybe_record_goal(text)
                if self._plan_pending:
                    # The reply to a proposed plan: "go ahead" approves it; anything else is a change to it.
                    reading = plan_reply(text)
                    if reading.source == "model":
                        self.emit("system_text", text=f"Read your reply as {'approval' if reading.choice == 'approve' else 'a change to the plan'} "
                                                      f"(Decision model {reading.model}: {reading.reason or 'no reason given'}).")
                    if reading.choice == "approve":
                        self._approve_plan()
                        return True
                    self._plan_pending = False
                elif getattr(self, "_verify_resume", False) and (_APPROVAL.match(text) or _CHECK_AGAIN.match(text)):
                    # "continue" / "check again" after checks failed: run the verify-and-fix loop again
                    self._verify_resume = False
                    self._fixing = True
                    self._begin_run(text, image)
                    return True
                elif getattr(self, "_stepwise_resume", None) and _APPROVAL.match(text):
                    # "continue" after a step-by-step build stopped: retry from the step that failed
                    self._stepwise, self._stepwise_resume = self._stepwise_resume, None
                    self._begin_run(text, image)
                    return True
                elif getattr(self.conversation, "plan_approved", False) and not is_continuation(text):
                    self._set_plan_approved(False)  # a new request: plan it afresh
                    self._stepwise_resume = None
                self._begin_run(text, image)
        elif message_type == "plan_response":
            if message.get("action") == "approve":
                if self._plan_pending and not self.busy:
                    self._approve_plan()
            elif self._plan_pending:  # cancel
                self._plan_pending = False
                self._set_plan_approved(False)
                self.emit("plan_cancelled")
                self.emit("system_text", text="Plan dropped. Nothing was changed.")
                self._start_next_queued()
        elif message_type == "set_mode":
            self.handle_mode_command(str(message.get("mode", "")), say=False)
        elif message_type == "desktop_status_request":
            threading.Thread(target=self._emit_desktop_status, daemon=True).start()
        elif message_type == "desktop_set":
            self.handle_control_command("on" if message.get("enabled") else "off", say=False)
        elif message_type == "desktop_permission":
            from wednesday import computer

            which = str(message.get("which", ""))
            if which in ("accessibility", "screen_recording"):
                computer.request_permission(which)
            self._emit_desktop_status()
        elif message_type == "queue_to_note":
            self._queue_to_note(message.get("index"))
        elif message_type == "memory_list":
            self.handle_memory_command('')
            if not getattr(self, "_goal_refine_started", False) and brief.recorded_goal(self.root) and not brief.goal_is_refined(self.root):
                self._goal_refine_started = True  # a goal recorded before it was restated: do it once
                self._refine_goal_later()
        elif message_type == "setup_checks_request":
            def _checks():
                checks = _setup_checks(self.frontier_model, self.cli_provider, self.root)
                self.emit("setup_checks", checks=checks, ok=not any(c["state"] == "fail" for c in checks))
            threading.Thread(target=_checks, daemon=True).start()  # may ask Ollama; never on the reader thread
        elif message_type == "memory_item":
            kind = "done" if message.get("action") == "done" else "open"
            try:
                idx = [int(message.get("index"))]
            except (TypeError, ValueError):
                idx = []
            if idx:
                (memory.complete_items if kind == "done" else memory.reopen_items)(self.root, idx)
            self.handle_memory_command('')
        elif message_type == "memory_forget":
            name = str(message.get('name', '')).strip()
            if not name:
                self.emit('error', message='Missing name to forget.')
            else:
                self.handle_memory_command(f'forget {name}')
        elif message_type == "memory_clear":
            self.handle_memory_command('clear')
        elif message_type == "scratch_list":
            self.handle_scratch_command('')
        elif message_type == "scratch_clear":
            self.handle_scratch_command('clear')
        elif message_type == "queue_list":
            self.handle_queue_command('')
        elif message_type == "queue_clear":
            self.handle_queue_command('clear')
        elif message_type == "new_session":
            self.handle_clear_command()
        elif message_type == "usage_request":
            self.handle_usage_command("")
        elif message_type == "configured_models_request":
            self.emit("configured_models", models=_models())
        elif message_type == "get_state":
            self._emit_settings()
            self.emit('todos_updated', todos=self._todos)
            self._emit_queue()
        elif message_type == "budget_request":
            self._emit_budget()
        elif message_type == "set_budget":
            self._set_budget(str(message.get("provider", "")).strip().lower(), message.get("usd"))
        elif message_type == "install_ollama":
            threading.Thread(target=self._install_ollama, daemon=True).start()
        elif message_type == "start_ollama":
            threading.Thread(target=self._start_ollama, daemon=True).start()
        elif message_type == "setup_status_request":
            threading.Thread(target=self._emit_setup_status, daemon=True).start()
        elif message_type == "save_api_key":
            threading.Thread(
                target=self._save_api_key, args=(str(message.get("provider", "")), str(message.get("key", ""))), daemon=True
            ).start()
        elif message_type == "transcribe_audio":
            threading.Thread(target=self._transcribe_audio, args=(message.get("id"), str(message.get("data", "")), str(message.get("mime", ""))), daemon=True).start()
        elif message_type == "installed_models_request":
            threading.Thread(target=self._emit_installed_models, daemon=True).start()
        elif message_type == "delete_model":
            threading.Thread(target=self._delete_model, args=(str(message.get("model", "")).strip(),), daemon=True).start()
        elif message_type == "connectors_request":
            threading.Thread(target=self._emit_connectors, daemon=True).start()
        elif message_type == "connector_connect":
            threading.Thread(target=self._connector_connect, args=(str(message.get("id", "")), str(message.get("token", "")),
                                                                   str(message.get("url", ""))), daemon=True).start()
        elif message_type == "connector_disconnect":
            from wednesday import connectors
            cid = str(message.get("id", ""))
            if cid in {c["id"] for c in connectors.CATALOG}:
                self.emit("connector_result", id=cid, ok=True, message=connectors.disconnect(cid))
            threading.Thread(target=self._emit_connectors, daemon=True).start()
        elif message_type == "connector_branch":
            threading.Thread(target=self._start_branch, args=(str(message.get("name", "")),), daemon=True).start()
        elif message_type == "git_recheck":
            from wednesday import connectors
            connectors.git_check(refresh=True)
            threading.Thread(target=self._emit_connectors, daemon=True).start()
        elif message_type == "install_git":
            threading.Thread(target=self._install_git, daemon=True).start()
        elif message_type == "connector_set":
            from wednesday import connectors
            cid = str(message.get("id", ""))
            if cid in {c["id"] for c in connectors.CATALOG}:
                connectors.set_project(self.root, cid, enabled=message.get("enabled"), auto_upload=message.get("auto_upload"))
            threading.Thread(target=self._emit_connectors, daemon=True).start()
        elif message_type == "push_confirm":
            threading.Thread(target=self._push_confirm, args=(message.get("id"), str(message.get("message", "")), bool(message.get("confirm_main"))), daemon=True).start()
        elif message_type == "push_cancel":
            if self._pending_push and self._pending_push["id"] == message.get("id"):
                self._pending_push = None
                self.emit("system_text", text="Push cancelled. Nothing was committed or sent.")
        elif message_type == "connector_create_repo":
            threading.Thread(target=self._create_repo, args=(str(message.get("name", "")), message.get("private", True) is not False), daemon=True).start()
        elif message_type == "github_repos_request":
            def _repos():
                ok, repos = _connectors().list_repos()
                self.emit("github_repos", ok=ok, repos=repos if ok else [], message="" if ok else repos)
            threading.Thread(target=_repos, daemon=True).start()
        elif message_type == "connector_link_repo":
            threading.Thread(target=self._link_repo, args=(str(message.get("repo", "")),), daemon=True).start()
        elif message_type == "connector_pull":
            threading.Thread(target=self._git_pull, args=(bool(message.get("merge")),), daemon=True).start()
        elif message_type == "connector_upload":
            threading.Thread(target=self._connector_upload, args=(str(message.get("message", "")), False), daemon=True).start()
        elif message_type == "session_check_request":
            def _session():
                steps = _session_check(self.frontier_model, self.cli_provider)
                self.emit("session_check", steps=steps, ok=not any(x["state"] == "fail" for x in steps), model=self.frontier_model)
            threading.Thread(target=_session, daemon=True).start()
        elif message_type == "auto_free_setup":
            threading.Thread(target=self._auto_free_setup, args=(bool(message.get("keep_planner")),), daemon=True).start()
        elif message_type == "install_cli":
            threading.Thread(target=self._install_cli, args=(str(message.get("provider", "")),), daemon=True).start()
        elif message_type == "cancel_pull":
            name = self._normalize_model_name(str(message.get("model", "")))
            if name in StdioServer._pulling:
                StdioServer._cancelled_pulls.add(name)
        elif message_type == "signin_code":
            self._signin_code(str(message.get("code", "")))
        elif message_type == "relogin":
            threading.Thread(target=self._relogin, args=(str(message.get("provider", "")),), daemon=True).start()
        elif message_type == "setup_use_login":
            threading.Thread(target=self._use_login, args=(str(message.get("provider", "")),), daemon=True).start()
        elif message_type == "setup_choose_orchestrator":
            self._choose_orchestrator(str(message.get("model", "")).strip(), typed=bool(message.get("typed")))
        elif message_type == "pull_model":
            use_as = message.get("use_as") if isinstance(message.get("use_as"), dict) else None
            threading.Thread(target=self._pull_model, args=(str(message.get("model", "")), use_as, str(message.get("ctx", ""))), daemon=True).start()
        elif message_type == "upgrade_check":
            threading.Thread(target=self._upgrade_check, daemon=True).start()
        elif message_type == "goal_set":
            text = str(message.get("text", "")).strip()[: brief.MAX_GOAL_CHARS]
            if len(text) >= 8 and brief.set_goal_by_user(self.root, text):
                self.handle_memory_command("")
        elif message_type == "set_decision_model":
            self._set_decision_model(str(message.get("model", "")))
        elif message_type == "research_models":
            threading.Thread(target=self._research_models, daemon=True).start()
        elif message_type == "research_adopt":
            threading.Thread(
                target=self._adopt_researched,
                args=(str(message.get("model", "")), str(message.get("modality", "")), message.get("replace") or None, bool(message.get("delete_old"))),
                daemon=True,
            ).start()
        elif message_type == "upgrade_apply":
            threading.Thread(target=self._upgrade_apply, daemon=True).start()
        elif message_type == "finish_project_setup":
            self._finish_project_setup()
        elif message_type == "orchestrator_options_request":
            # Off the reader thread: a Gemini key makes the list fetch hit the network.
            threading.Thread(target=self._emit_orchestrator_options, daemon=True).start()
        elif message_type == "set_model":
            model = str(message.get('model', '')).strip()
            if model:
                if problem := self._switch_orchestrator(model):
                    self.emit("error", message=problem)
                self._emit_settings()
        elif message_type == "advanced_model_request":
            self._emit_advanced_model()
        elif message_type == "delegate_options_request":
            modality = str(message.get('modality', '')).strip().lower()
            if modality not in delegate_target.ALL_MODALITIES:
                self.emit("error", message=f"Unknown task type: {modality}")
            else:
                self.emit("delegate_options", modality=modality, **_delegate_options(modality))
        elif message_type == "set_delegate_target":
            modality = str(message.get('modality', '')).strip().lower()
            target = str(message.get('target', '')).strip()
            if modality not in delegate_target.ALL_MODALITIES:
                self.emit("error", message=f"Unknown task type: {modality}")
            else:
                try:
                    delegate_target.apply(modality, target)
                except delegate_target.InvalidTarget as exc:
                    if message.get("inline"):  # from the setup screen: show it there, not in the chat
                        self.emit("setup_result", ok=False, message=str(exc))
                    else:
                        self.emit("error", message=str(exc))
                else:
                    self._emit_advanced_model()
                    parsed = delegate_target.get(modality)
                    if parsed.kind == "ollama" and modality in delegate_target.MODALITIES:
                        warning = _quietly(model_advice.writer_warning, modality, parsed.model, detect_hardware(),
                                           _installed_model_names(OllamaBackend()), self.frontier_model)
                        if warning and message.get("inline"):
                            self.emit("setup_result", ok=True, message=f"Saved: {parsed.model}. {warning}", warning=True)
                        elif warning:
                            self.emit("system_text", text=f"Saved: {parsed.model} for {modality}. {warning}")
        elif message_type == "set_auto":
            self.auto_approve = bool(message.get('enabled', False))
            save_auto_approve(self.root, self.auto_approve)
            self._emit_settings()
        elif message_type == "set_stream":
            self.stream_output = message.get('enabled', False)
            self._emit_settings()
        elif message_type == "approval_response":
            self._resolve(str(message.get('id', '')), str(message.get('decision', 'decline')))
        elif message_type == "cancel":
            self.handle_stop_command()
        elif message_type == "system_stats":
            self.emit("system_stats", **_system_stats())
        else:
            self.emit("error", message=f"Unknown message type: {message_type}")
        return True

    def handle_memory_command(self, arg: str, say: bool = False):
        said = ""
        if not arg:
            pass
        elif arg.startswith("clear"):
            memory.forget(self.root)
            said = "Cleared this folder's memory."
        elif arg.startswith("forget"):
            bits = arg.split(None, 1)
            name = bits[1].strip() if len(bits) > 1 else ""
            if not name:
                said = "Say which one to forget: /memory forget <name>."
            else:
                known = {f.get("name") for f in memory.list_facts(self.root)}
                memory.forget_fact(self.root, name)
                said = f"Forgot “{name}”." if name in known else f"There's no remembered fact called “{name}”."
        facts = memory.list_facts(self.root)
        narrative = memory.load(self.root)
        goal = _project_goal(self.root)
        try:
            progress = brief.recent_progress(brief.existing_brief(self.root), 5)
        except Exception:  # noqa: BLE001
            progress = []
        self.emit("memory", facts=facts, narrative=narrative, goal=goal, progress=progress)
        if say:
            if not said:
                lines = [f"• {f.get('name')}" + (f": {f.get('description')}" if f.get("description") else "") for f in facts]
                said = (f"Remembered for this folder ({len(facts)}):\n" + "\n".join(lines)) if facts else "Nothing is remembered for this folder yet."
                if narrative:
                    said += f"\nA note from the last session is saved ({len(narrative)} characters); see Overall goal → Last session."
                said += "\n/memory clear forgets everything; /memory forget <name> forgets one."
            self.emit("system_text", text=said)

    def handle_scratch_command(self, arg: str, say: bool = False):
        if not arg:
            scratchpad = self._scratchpad or Scratchpad(self.root)
            files = [{'path': str(f.relative_to(scratchpad.root)).replace("\\", "/"), 'size': f.stat().st_size} for f in scratchpad.files()]
            self.emit("scratch", files=files)
            if say:
                self.emit("system_text", text=("Scratchpad (drafts that aren't in your project):\n" + "\n".join(f"• {f['path']} ({f['size']} bytes)" for f in files)) if files else "The scratchpad is empty. It holds drafts the orchestrator makes outside your project.")
        elif arg.startswith("clear"):
            if self.busy:
                self.emit("error", message="A run is already in progress.")
            else:
                scratchpad = self._scratchpad or Scratchpad(self.root)
                scratchpad.clear()
                files = []
                self.emit("scratch", files=files)
                if say:
                    self.emit("system_text", text="Scratchpad cleared.")

    def handle_queue_command(self, arg: str, say: bool = False):
        if not arg:
            self._emit_queue()
            if say:
                with self._queue_lock:
                    waiting = [text for text, _ in self._queue]
                self.emit("system_text", text=("Waiting in the queue:\n" + "\n".join(f"{i}. {t}" for i, t in enumerate(waiting, 1))) if waiting else "Nothing is queued. What you send while a task runs waits here.")
        elif arg.startswith("clear"):
            with self._queue_lock:
                self._queue.clear()
            self._emit_queue()
            if say:
                self.emit("system_text", text="Queue cleared.")

    def handle_stop_command(self, say: bool = False):
        was_busy = self.busy
        self._cancel.set()
        _desktop_stop(True)
        with self._queue_lock:
            self._queue.clear()
        self._decline_all_pending()
        self._emit_queue()
        if say:
            self.emit("system_text", text="Stopping the running task (and clearing the queue)." if was_busy else "Nothing is running.")

    def handle_clear_command(self):
        if self.busy:
            self.emit("error", message="A run is already in progress.")
        else:
            self.conversation = Conversation(memory=memory.load(self.root), facts=memory.facts_for_prompt(self.root))
            self._todos = []  # Reset todos when starting a new session
            self.emit("session_reset")
            self.emit("todos_updated", todos=self._todos)  # Emit empty todos on session reset
            with self._queue_lock:
                self._queue.clear()
            self._emit_queue()

    def handle_usage_command(self, arg: str = "", say: bool = False) -> None:
        if arg:
            command = arg.split(" ")[0]
            if command == "/memory":
                self.handle_memory_command("")
            elif command == "/scratch":
                self.handle_scratch_command("")
            elif command == "/queue":
                self.handle_queue_command("")
            elif command == "/stop":
                self.handle_stop_command()
            elif command == "/clear" or command == "/new":
                self.handle_clear_command()
            elif command == "/models" or command == "/installed" or command == "/catalog" or command == "/doctor" or command == "/scan":
                self.handle_catalog_command(command)
            elif command == "/model":
                self.handle_model_command("")
            elif command == "/auto":
                self.handle_auto_command("")
            elif command == "/run":
                self.handle_run_command("")
            elif command == "/help":
                self.handle_help_command()
            elif command == "/compact":
                self.handle_compact_command()
            elif command == "/summary":
                self.handle_summary_command()
            elif command == "/tell":
                self.handle_tell_command("")
            elif command == "/btw":
                self.handle_btw_command("")
            elif command == "/why":
                self.handle_why_command()
            elif command == "/stream":
                self.handle_stream_command("")
            else:
                self.emit("usage", command=command, message=f"Usage for {command} not found.")
        else:
            # Bare /usage crashed the whole backend process before this fix:
            # usage_store has no get_all_time_totals()/get_previous_session_totals()
            # -- the real functions are all_time(root)/previous_session(root, id) --
            # and handle() has no try/except around dispatch, so the AttributeError
            # propagated out of serve_forever()'s loop and killed the session.
            try:
                previous = usage_store.previous_session(self.root, self.session_id)
                total = usage_store.all_time(self.root)
            except OSError:
                previous, total = None, None
            self.emit(
                "usage",
                previous_session=_jsonable_stats(previous) if previous else None,
                all_time=_jsonable_stats(total) if total else None,
            )
            if say:
                self.emit("system_text", text=_usage_text(previous, total))

    def handle_catalog_command(self, cmd: str, say: bool = False):
        if cmd == "/models":  # best fit for this machine, and what is on disk: one command for both
            self.emit("models", models=_models())
            self.emit("installed", models=_installed())
        elif cmd == "/installed":
            self.emit("installed", models=_installed())
        elif cmd == "/catalog":
            self.emit("catalog", items=_catalog())
        elif cmd == "/doctor":
            # Off the reader thread: it asks each provider whether its key works.
            threading.Thread(target=lambda: self.emit("doctor", checks=_doctor(self.frontier_model, self.cli_provider)), daemon=True).start()
        elif cmd == "/scan":
            stats = _system_stats()
            self.emit("system_stats", **stats)
            if say:
                hw = stats["hardware"]
                gpus = ", ".join(f"{g['name']} ({g['vram_gb']} GB)" for g in hw.get("gpus", [])) or "none"
                self.emit("system_text", text=f"This computer: {hw.get('os')} {hw.get('arch')} · {hw.get('cpu_cores')} cores · {hw.get('ram_gb')} GB memory · GPU {gpus} · {hw.get('free_disk_gb')} GB free disk")

    def _emit_orchestrator_options(self):
        try:
            options = _orchestrator_options()
        except Exception:  # noqa: BLE001 - a nicer dropdown, never a reason to fail
            options = []
        self.emit("orchestrator_options", options=options, current=self.frontier_model)

    # --- paid image spending: this month's total and the optional monthly limit ---

    def _emit_budget(self) -> None:
        self.emit("budget", providers=[spend.summary(p) for p in sorted(config.IMAGE_MODEL_CHOICES)])

    def handle_budget_command(self, arg: str) -> None:
        """`/budget` shows this month's paid image spending; `/budget gemini 10`
        sets a monthly limit and `/budget gemini off` removes it -- the same as
        `wednesday budget` in the terminal."""
        parts = arg.split()
        if len(parts) >= 2:
            raw = parts[1].lstrip("$").lower()
            if raw in ("off", "none", "no"):
                self._set_budget(parts[0].lower(), None)
            else:
                try:
                    amount: float | None = float(raw)
                except ValueError:
                    amount = None
                if amount is None:
                    return self.emit("error", message=f"{parts[1]!r} isn't an amount. Use `/budget gemini 10` or `/budget gemini off`.")
                self._set_budget(parts[0].lower(), amount)
        lines = []
        for provider in sorted(config.IMAGE_MODEL_CHOICES):
            row = spend.summary(provider)
            limit = f"of ${row['limit']:.2f}" if row["limit"] else "(no limit set)"
            lines.append(f"{provider}: ${row['spent']:.2f} {limit} this month, {row['images']} image{'s' if row['images'] != 1 else ''}")
        self.emit("system_text", text="\n".join(lines))
        self._emit_budget()

    def _set_budget(self, provider: str, usd) -> None:
        """Set a provider's monthly limit for paid image generation, or (usd
        null) remove it. Saved globally, with the keys: the credit and the bill
        belong to the account, not to a project."""
        if provider not in config.IMAGE_MODEL_CHOICES:
            return self.emit("error", message=f"Unknown provider {provider!r}.")
        if usd is not None:
            if isinstance(usd, bool) or not isinstance(usd, (int, float)) or not 0 < usd <= 100_000:
                return self.emit("error", message=f"{usd!r} isn't an amount. Give a number of dollars, or clear the limit.")
        spend.set_budget(provider, None if usd is None else float(usd))
        self._emit_budget()

    # --- first-run setup: keys, logins and the default orchestrator --------------

    def _emit_setup_status(self) -> None:
        try:
            self.emit("setup_status", **_setup_status(self.frontier_model, self.cli_provider))
        except Exception:  # noqa: BLE001 - a status panel must never take the session down
            pass

    def _install_ollama(self) -> None:
        """One click: download Ollama's own release, check its checksum, install it and start it.
        The UI asks for a confirmation (size, source, where it goes) before it sends this."""
        if not self._ollama_lock.acquire(blocking=False):
            return  # already installing
        try:
            if ollama_install.installed():
                ollama_install.start(lambda p: self.emit("ollama_install", **p))
                message = "Ollama was already installed; it's running now."
            else:
                message = ollama_install.install(lambda p: self.emit("ollama_install", **p))
            self.emit("ollama_install", state="done", message=message)
            self._setup_result(True, message)
        except ollama_install.InstallError as exc:
            self.emit("ollama_install", state="failed", message=str(exc))
            self._setup_result(False, str(exc))
        except Exception as exc:  # noqa: BLE001 - say it, never take the session down
            text = f"Installing Ollama stopped: {str(exc)[:300]}. You can install it from {ollama_install.DOWNLOAD_PAGE}."
            self.emit("ollama_install", state="failed", message=text)
            self._setup_result(False, text)
        finally:
            self._ollama_lock.release()
            self._emit_setup_checks_safe()

    def _start_ollama(self) -> None:
        if not self._ollama_lock.acquire(blocking=False):
            return
        try:
            ollama_install.start(lambda p: self.emit("ollama_install", **p))
            self.emit("ollama_install", state="done", message="Ollama is running.")
            self._setup_result(True, "Ollama is running.")
        except ollama_install.InstallError as exc:
            self.emit("ollama_install", state="failed", message=str(exc))
            self._setup_result(False, str(exc))
        finally:
            self._ollama_lock.release()
            self._emit_setup_checks_safe()

    def _emit_setup_checks_safe(self) -> None:
        try:
            checks = _setup_checks(self.frontier_model, self.cli_provider, self.root)
            self.emit("setup_checks", checks=checks, ok=not any(c["state"] == "fail" for c in checks))
        except Exception:  # noqa: BLE001
            pass

    def _transcribe_audio(self, request_id: object, data: str, mime: str) -> None:
        from . import transcribe

        text, problem = transcribe.transcribe(data, mime)
        self.emit("voice_transcript", id=request_id, ok=text is not None, text=text or "", message=problem or "")

    def _setup_result(self, ok: bool, message: str) -> None:
        self.emit("setup_result", ok=ok, message=message)
        self._emit_setup_status()
        self._emit_settings()
        self._emit_orchestrator_options()
        self._emit_advanced_model()

    def _make_default_orchestrator(self, model: str, auth: dict) -> None:
        """Set `model` as the orchestrator: as the default every project starts
        from (what `wednesday setup` saves), and for this session. A project
        that already has its own saved models is updated too, or its file
        would just put the old one back."""
        from wednesday import cli

        config.save({config.FRONTIER_MODEL_ENV_VAR: model, **auth})
        if project_models.source() == "project":
            project_models.save({config.FRONTIER_MODEL_ENV_VAR: model, **auth})
        self.frontier_model = model
        self.cli_provider = cli._cli_provider_for(model, explicit=False)

    def _save_api_key(self, provider: str, raw_key: str) -> None:
        """Save an API key (globally, in the private config file -- keys aren't
        per project), after asking the provider whether it accepts it. The key
        is never echoed back or put in an event."""
        from wednesday import cli

        env_var = config.FRONTIER_PROVIDERS.get(provider) if provider in _SETUP_PROVIDERS else None
        if not env_var:
            return self._setup_result(False, f"Unknown provider {provider!r}.")
        label = _PROVIDER_LABELS[provider]
        key = provider_check.clean_key(raw_key)
        if not provider_check.looks_like_a_key(key):
            return self._setup_result(False, "That doesn't look like an API key (it's empty, too short, or has spaces in it). Copy the whole key from the provider's page.")
        status, detail = provider_check.check_key(provider, key)
        if status == provider_check.REJECTED:
            return self._setup_result(False, f"{label} rejected that key ({detail}). Check it was copied completely, and that it's a key for {label}.")
        # Asked *before* saving: the new key itself would make the current
        # (default, never-chosen) model look ready and nothing would be chosen.
        was_ready, _ = _orchestrator_readiness(self.frontier_model, self.cli_provider)
        config.save({env_var: key})
        note = "" if status == provider_check.OK else f" I couldn't check it right now — {detail} — so it's saved as typed."
        if was_ready:
            return self._setup_result(True, f"Saved your {label} key.{note}")
        try:
            models = cli._provider_models(provider)
        except Exception:  # noqa: BLE001
            models = []
        model = (models or config.FRONTIER_MODEL_CHOICES.get(provider) or [""])[0]
        self._make_default_orchestrator(model, {config.AUTH_METHOD_ENV_VAR: config.AUTH_API_KEY, config.FRONTIER_PROVIDER_ENV_VAR: provider})
        self._setup_result(True, f"Saved your {label} key and chose {model} to plan and review your work.{note} You can change it any time in Models.")

    def _emit_connectors(self) -> None:
        from wednesday import connectors
        try:
            self.emit("connectors", items=connectors.summary(self.root))
        except Exception as exc:  # a panel refresh must never take the backend down
            self.emit("connectors", items=[], error=str(exc)[:200])

    def _connector_connect(self, connector: str, token: str, url: str = "") -> None:
        from wednesday import connectors
        ok, message = connectors.connect(connector, token, url)
        self.emit("connector_result", id=connector, ok=ok, message=message)
        self._emit_connectors()

    def _start_branch(self, name: str) -> None:
        """Work on a branch: after linking or creating a repository, or with /branch <name>."""
        from wednesday import connectors
        if self.busy:
            return self._push_said(False, "A task is still changing files. Start the branch when it has finished.")
        ok, text = connectors.start_branch(self.root, name or connectors.suggest_branch(self._requests[-1] if getattr(self, "_requests", None) else ""))
        self._push_said(ok, text, branch_started=ok)

    def _install_git(self) -> None:
        from wednesday import connectors
        ok, text = connectors.install_git()
        self.emit("connector_result", id="github", ok=ok, message=text)
        self._emit_connectors()

    def _connector_upload(self, message: str, automatic: bool) -> None:
        """Every push starts here, and only *proposes* it: the user sees exactly what would be pushed
        where and confirms (`push_confirm`) before anything is committed or sent."""
        from wednesday import connectors
        if not connectors.enabled(self.root, "github"):
            return self._push_said(False, "GitHub isn't switched on for this project. Turn it on in Connectors.")
        if self.busy and not automatic:
            return self._push_said(False, "A task is still changing files. Ask again when it has finished.")
        info = connectors.preview(self.root, message)
        if not info["ok"]:
            return self._push_said(False, info["problem"])
        if info["nothing"]:
            return self._push_said(True, "Nothing to upload: no changes, and GitHub already has every commit.")
        self._push_seq += 1
        self._pending_push = {"id": self._push_seq, "fingerprint": info.pop("fingerprint"), "branch": info["branch"], "protected": info["protected"]}
        self.emit("push_proposal", id=self._push_seq, automatic=automatic, **info)

    def _create_repo(self, name: str, private: bool) -> None:
        """One click for a new project: create the GitHub repository, link this folder, then show the
        usual push card for the first commit (nothing is committed or pushed until it is confirmed)."""
        from wednesday import connectors
        if self.busy:
            return self._push_said(False, "A task is still changing files. Create the repository when it has finished.")
        ok, text = connectors.create_repo(self.root, name, private)
        self._push_said(ok, text, branch_offer=connectors.suggest_branch() if ok else "")
        if ok:
            self._connector_upload("Initial commit", False)

    def _link_repo(self, repo: str) -> None:
        """Link this folder to an existing GitHub repository and bring its files down."""
        if self.busy:
            return self._push_said(False, "A task is still changing files. Link the repository when it has finished.")
        ok, text = _connectors().link_repo(self.root, repo)
        self._push_said(ok, text, branch_offer=_connectors().suggest_branch() if ok else "")
        if ok:
            self.conversation.project_snapshot = ""  # the files changed: the next task looks again
            self.handle_memory_command("")

    def _git_pull(self, merge: bool = False) -> None:
        """Pull from GitHub (fast-forward, or a merge when asked). Never while a task is changing files."""
        conn = _connectors()
        if not conn.github_token():
            return self._push_said(False, "Connect GitHub first: click Connectors in the top bar and paste a token.")
        if self.busy:
            return self._push_said(False, "A task is still changing files. Pull when it has finished.")
        with self._upload_lock:
            result = conn.pull(self.root, merge)
        if result.get("ok"):
            self.conversation.project_snapshot = ""
        self._push_said(bool(result.get("ok")), result["message"], needs_merge=bool(result.get("needs_merge")),
                        conflicts=result.get("conflicts") or [])

    def _push_said(self, ok: bool, text: str, **extra) -> None:
        self.emit("connector_result", id="github", ok=ok, message=text, **extra)
        self.emit("system_text", text=("✓ " if ok else "GitHub: ") + text)
        self._emit_connectors()

    def _push_confirm(self, push_id: object, message: str, confirm_main: bool) -> None:
        from wednesday import connectors
        pending = self._pending_push
        if not pending or pending["id"] != push_id:
            return self._push_said(False, "That push request is out of date. Ask again to see what would be pushed now.")
        if pending["protected"] and not confirm_main:
            return self._push_said(False, f"Not pushed: confirm that you mean to push to `{pending['branch']}` first.")
        if self.busy:
            return self._push_said(False, "A task started changing files after you asked. Nothing was pushed; ask again when it finishes.")
        with self._upload_lock:
            if connectors.fingerprint(self.root) != pending["fingerprint"] or (connectors.git_status(self.root).get("branch") != pending["branch"]):
                self._pending_push = None
                return self._push_said(False, "The project changed since you reviewed it (files or branch). Nothing was pushed; ask again to review the new state.")
            self._pending_push = None
            ok, text = connectors.upload(self.root, message, allow_protected=pending["protected"] and confirm_main)
        self._push_said(ok, text)

    def _relogin(self, provider: str, then: Callable[[], None] | None = None) -> bool:
        """Sign in again with the provider's own CLI (`claude auth login`). It opens the browser; if it
        can't, it prints a link and may ask for a code. Both used to be swallowed (the output was only
        read at the end, and stdin was closed), so the sign-in looked dead. Now the link reaches the app
        as `signin_link` (shown as a button), a pasted code goes back through `signin_code`, and the
        login is checked to really answer before it's called done. True when signed in."""
        import re
        import subprocess

        spec = config.FRONTIER_CLI_AUTH.get(provider) if provider in _SETUP_PROVIDERS else None
        if spec is None:
            self._setup_result(False, f"Unknown provider {provider!r}.")
            return False
        if not cli_transport.available(provider):
            self._setup_result(False, cli_transport.requirements_message(provider))
            return False
        args = spec.get("login_args")
        name = _PROVIDER_LABELS.get(provider, provider.title())
        if not args:
            self._setup_result(False, f"`{spec['command']}` can't open its sign-in from here: {spec['login_hint']}, then click “Sign in again” once more to check it.")
            return False
        command = shutil.which(spec["command"]) or spec["command"]
        self.emit("system_text", text=f"Opening your browser to sign in to {name}… finish there and this window will carry on.")
        try:
            proc = subprocess.Popen([command, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        except OSError as exc:
            self._setup_result(False, f"Couldn't start `{spec['command']}`: {exc}")
            return False
        self._login_proc = proc
        seen = bytearray()
        shown: set[str] = set()

        def read() -> None:
            while chunk := os.read(proc.stdout.fileno(), 4096):
                seen.extend(chunk)
                text = seen.decode("utf-8", "replace")
                for match in re.finditer(r"https://\S+", text):
                    url, after = match.group(0), text[match.end():match.end() + 1]
                    if url not in shown and after.isspace():  # only a complete link (a chunk can end mid-link)
                        shown.add(url)
                        self.emit("signin_link", provider=provider, url=url, code_prompt="code" in text.lower())

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        try:
            proc.wait(timeout=LOGIN_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            proc.kill()
            self._end_login()
            self._setup_result(False, "Sign-in timed out after 5 minutes. Click “Sign in again” to retry.")
            return False
        reader.join(2)
        self._end_login()
        if proc.returncode != 0:
            tail = seen.decode("utf-8", "replace").strip().splitlines()[-1:] or ["it stopped without signing in"]
            self._setup_result(False, f"Sign-in didn't finish: {tail[0][:200]}. Try again.")
            return False
        works, why = cli_transport.probe(provider)
        if not works:
            self._setup_result(False, f"Signed in, but `{spec['command']}` still doesn't answer: {why[:200]}")
            return False
        self.emit("signin_needed", provider="")
        if then:
            then()
            return True
        self._emit_setup_status()
        self._setup_result(True, f"Signed in to {name}. You can send your message again.")
        return True

    def _auto_free_setup(self, keep_planner: bool = False) -> None:
        """No paid model: let Wednesday pick everything. The planner and the writers come from the same
        balanced choice the rest of the app uses (`recommendations()`: the best that runs well on this
        machine, already-installed models first, one shared model when two won't fit in memory), every
        task type is left on automatic, and whatever isn't on disk is downloaded one at a time through
        `_pull_model` (the same fit check, progress under ctx "auto-setup", cancellable). Progress and
        the outcome go out as `auto_setup` events."""
        if not self._auto_setup_lock.acquire(blocking=False):
            return
        try:
            def say(state: str, message: str, **extra) -> None:
                self.emit("auto_setup", state=state, message=message, **extra)

            ollama = OllamaBackend()
            if not ollama.is_running():
                say("failed", "Ollama isn't running. Install or start it first (step 1), then try again.")
                return
            installed = _installed_model_names(ollama)
            hardware = detect_hardware()
            if keep_planner:
                # The writers only (Automatic with a planner already chosen, paid or local).
                plan = model_advice.automatic_plan(hardware, installed, self.frontier_model)
                planner = None
            else:
                # The planner runs at every step: the fastest reliable model that fits beside the writers.
                planner = model_advice.recommended_planner(hardware, installed)
                plan = model_advice.automatic_plan(hardware, installed, f"ollama/{planner}" if planner else "")
            writers = {m: r["model"] for m, r in plan["roles"].items()}
            if not keep_planner:
                planner = planner or writers.get("general") or writers.get("coding") or writers.get("docs")
            if not writers or (not keep_planner and not planner):
                say("failed", "No open-weight model fits this computer's memory and disk, so a free setup isn't possible here. A paid model would still work.")
                return
            for modality in delegate_target.MODALITIES:
                delegate_target.clear(modality)  # every task type on automatic
            needed = list(dict.fromkeys([*([planner] if planner else []), *writers.values()]))
            missing = [n for n in needed if n not in installed and f"{n}:latest" not in installed]
            say("downloading" if missing else "choosing", (f"Planner: {planner}. " if planner else "") + "Writers: " + ", ".join(f"{m} {n}" for m, n in writers.items()) + ".",
                planner=planner, writers=writers, downloads=missing)
            for name in missing:
                if not self._pull_model(name, None, ctx="auto-setup"):
                    say("failed", f"Stopped: {name} wasn't downloaded. Nothing else was changed; you can try again or pick models yourself (Advanced).")
                    return
            if keep_planner:
                self._emit_advanced_model()
                self._emit_setup_status()
                names = sorted(set(writers.values()))
                say("done", f"All set: {names[0]} does all the writing." if len(names) == 1 else f"All set: {', '.join(names)} do the writing.",
                    planner=None, writers=writers)
                return
            self._choose_orchestrator(f"ollama/{planner}")
            self._emit_advanced_model()
            say("done", f"All set: {planner} plans the work" + (" and also writes it" if set(writers.values()) == {planner} else f"; {', '.join(sorted(set(writers.values()) - {planner}))} also write") + ". Everything runs on this computer, free.",
                planner=planner, writers=writers)
        finally:
            self._auto_setup_lock.release()

    def _install_cli(self, provider: str) -> None:
        """One click: install the provider's own tool (Claude Code, Codex or the Gemini CLI; see
        `cli_install`), then go straight on to signing in and use the login once it answers
        (`_use_login`). The app asks the person to confirm before sending this."""
        from wednesday import cli_install

        if provider not in cli_install.TOOLS:
            return self._setup_result(False, f"Nothing to install for {provider!r}.")
        if not self._cli_install_lock.acquire(blocking=False):
            return
        name = cli_install.TOOLS[provider]["name"]
        try:
            self.emit("cli_install", provider=provider, state="installing", line="Starting…")
            cli_install.install(provider, lambda line: self.emit("cli_install", provider=provider, state="installing", line=line[:200]))
        except cli_install.InstallError as exc:
            self.emit("cli_install", provider=provider, state="failed", line=str(exc))
            self._setup_result(False, str(exc))
            return
        except Exception as exc:  # noqa: BLE001 - say it, never take the session down
            text = f"Installing {name} stopped: {str(exc)[:200]}"
            self.emit("cli_install", provider=provider, state="failed", line=text)
            self._setup_result(False, text)
            return
        finally:
            self._cli_install_lock.release()
        self.emit("cli_install", provider=provider, state="done", line=f"{name[0].upper() + name[1:]} is installed.")
        self._emit_setup_status()
        self._use_login(provider)  # signed in already: saved; signed out: the sign-in opens (where the tool has one)

    def _end_login(self) -> None:
        self._login_proc = None
        self.emit("signin_link", provider="", url="", code_prompt=False)

    def _signin_code(self, code: str) -> None:
        """The code the sign-in page showed, pasted into the app, handed to the waiting CLI."""
        proc = getattr(self, "_login_proc", None)
        code = code.strip()
        if not proc or proc.poll() is not None or not code or len(code) > 4096 or "\n" in code:
            return
        try:
            proc.stdin.write(code.encode() + b"\n")
            proc.stdin.flush()
        except OSError:
            pass

    def _use_login(self, provider: str) -> None:
        """Use a provider's own CLI login (a subscription) as the orchestrator,
        after checking the CLI is installed and actually answers -- signed out,
        it doesn't, and saving it would only fail on the first task."""
        from wednesday import cli

        spec = config.FRONTIER_CLI_AUTH.get(provider) if provider in _SETUP_PROVIDERS else None
        if spec is None:
            return self._setup_result(False, f"Unknown provider {provider!r}.")
        if not cli_transport.available(provider):
            return self._setup_result(False, cli_transport.requirements_message(provider))
        model = config.FRONTIER_MODEL_CHOICES[provider][0]

        def save() -> None:
            self._make_default_orchestrator(model, {config.AUTH_METHOD_ENV_VAR: config.AUTH_CLI_LOGIN, config.FRONTIER_PROVIDER_ENV_VAR: provider})
            self._setup_result(True, f"Using your {spec['command']} login: {model} will plan and review your work (it draws on your subscription).")

        works, why = cli_transport.probe(provider)
        if works:
            return save()
        if cli_transport.looks_like_limit(why):
            return self._setup_result(False, f"`{spec['command']}` didn't answer: {why}. {cli._cli_failure_advice(provider, why)}")
        # Signed out (or never signed in): start the web sign-in right here instead of sending the
        # user to a terminal, then use the login once it really answers.
        self._relogin(provider, then=save)

    def _choose_orchestrator(self, model: str, typed: bool = False) -> None:
        """Pick one of the orchestrators that can run here (as listed in the
        Models section): a downloaded local model, or a cloud one with a key or
        login. A local model too big for this machine is refused."""
        from wednesday import cli

        match = next((auth for m, _label, auth in cli._model_choices() if m == model), None)
        if match is None and typed and model:
            # A model id typed in by hand: same rules as `/model <id>` (refused, with
            # the reason, when a local model is too big for this machine).
            if problem := self._switch_orchestrator(model):
                return self._setup_result(False, problem)
            return self._setup_result(True, f"{model} will plan and review your work.")
        if match is None:
            return self._setup_result(False, f"{model or 'That model'} isn't available here yet.")
        if model.startswith(local_transport.PREFIXES):
            if why := model_fit.selection_problem(local_transport.model_name(model)):
                return self._setup_result(False, f"Can't use {local_transport.model_name(model)}: {why}.")
        self._make_default_orchestrator(model, match)
        warning = None
        if model.startswith(local_transport.PREFIXES):
            warning = _quietly(model_advice.planner_warning, local_transport.model_name(model), detect_hardware(), _installed_model_names(OllamaBackend()))
        self._setup_result(True, f"{model} will plan and review your work." + (f" {warning}" if warning else ""))

    # --- downloading open-weight models from the setup screen ---------------------

    _pulling: set[str] = set()
    _cancelled_pulls: set[str] = set()  # downloads the person asked to stop; checked on each progress event

    @staticmethod
    def _normalize_model_name(raw: str) -> str:
        name = raw.strip()
        for prefix in local_transport.PREFIXES:
            if name.startswith(prefix):
                name = name[len(prefix):]
        return name if ":" in name else f"{name}:latest"

    def _pull_model(self, raw_name: str, use_as: dict | None, ctx: str = "") -> bool:
        """Download an Ollama model (progress as `pull_progress` events, the end
        as `pull_result`) and, if asked, make it the orchestrator or a task
        type's model. A model that isn't recommended for this machine -- too big
        for its memory, no room on the disk, or a size that can't be confirmed --
        is refused *before* anything is downloaded."""
        import re
        import time as _time

        from wednesday import upgrades

        name = self._normalize_model_name(raw_name)

        def result(ok: bool, message: str, **extra) -> bool:
            self.emit("pull_result", model=name, ok=ok, message=message, ctx=ctx, **extra)
            self._emit_setup_status()
            self._emit_orchestrator_options()
            if use_as and use_as.get("modality"):
                self.emit("delegate_options", modality=str(use_as["modality"]), **_delegate_options(str(use_as["modality"])))
            return ok

        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._\-/]*:[A-Za-z0-9._\-]+", name):
            return result(False, f"{raw_name.strip()!r} isn't a model name Ollama understands (like llama3.1:8b).", blocked=True)
        if name in StdioServer._pulling:
            return result(False, f"{name} is already downloading.")
        ollama = OllamaBackend()
        if not ollama.is_running():
            return result(False, "Ollama isn't running. Open the Ollama app (or run `ollama serve`), then try again.")
        try:
            problem = model_fit.download_problem(name)
        except Exception as exc:  # noqa: BLE001
            problem = f"couldn't check whether it fits ({exc})"
        if problem:
            return result(False, f"Not downloaded: {name} isn't recommended for this machine: {problem}.", blocked=True)

        StdioServer._pulling.add(name)
        StdioServer._cancelled_pulls.discard(name)
        failure: list[str] = []
        last = [0.0]

        def on_progress(event: dict) -> None:
            if name in StdioServer._cancelled_pulls:
                raise PullCancelled(name)  # closes the stream, which stops Ollama's download
            if event.get("error"):
                failure.append(str(event["error"]))
                return
            now = _time.monotonic()
            if now - last[0] >= 0.25 or event.get("status") == "success":
                last[0] = now
                self.emit("pull_progress", model=name, status=str(event.get("status", "")),
                          completed=event.get("completed"), total=event.get("total"), ctx=ctx)

        try:
            self.emit("pull_progress", model=name, status="starting", completed=None, total=None, ctx=ctx)
            ollama.ensure_available(name, on_progress=on_progress)
        except PullCancelled:
            StdioServer._pulling.discard(name)
            StdioServer._cancelled_pulls.discard(name)
            return result(False, f"Cancelled downloading {name}. Nothing was installed.", cancelled=True)
        except Exception as exc:  # noqa: BLE001
            StdioServer._pulling.discard(name)
            StdioServer._cancelled_pulls.discard(name)
            return result(False, f"Couldn't download {name}: {exc}")
        StdioServer._pulling.discard(name)
        if failure:
            return result(False, f"Couldn't download {name}: {failure[0]}")
        upgrades.mark_managed(name)

        used = ""
        if use_as and use_as.get("orchestrator"):
            self._choose_orchestrator(f"ollama/{name}")
            used = " and set as the orchestrator"
        elif use_as and use_as.get("decision"):
            project_models.save({config.DECISION_MODEL_ENV_VAR: name})
            self._emit_decision()
            used = " and set as the Decision model"
        elif use_as and use_as.get("modality"):
            modality = str(use_as["modality"])
            try:
                delegate_target.apply(modality, name)
            except delegate_target.InvalidTarget as exc:
                return result(False, f"Downloaded {name}, but it can't be used for {modality}: {exc}")
            self._emit_advanced_model()
            used = f" and set for {modality}"
        return result(True, f"Downloaded {name}{used}.")

    # --- upgrading the installed open-weight models (the terminal's `wednesday upgrade`) -------------

    def _compute_upgrade_plan(self):
        """(plan, ollama) for this machine, or (None, why) when Ollama can't be asked."""
        from wednesday import upgrades

        ollama = OllamaBackend()
        if not ollama.is_running():
            return None, "Ollama isn't running. Open the Ollama app (or run `ollama serve`), then check again."
        try:
            on_disk = {m["name"]: int(m.get("size") or 0) for m in ollama.list_installed()}
        except Exception as exc:  # noqa: BLE001
            return None, f"Couldn't ask Ollama what is installed ({exc})."
        return upgrades.plan(detect_hardware(), on_disk, keep=upgrades.local_orchestrator(), pinned=upgrades.pinned_roles()), ollama

    def _upgrade_check(self, say: bool = False) -> None:
        """Is there a better open-weight model that fits this machine? Compares what is installed
        with the catalog's balanced pick for this hardware (memory, speed, disk); it doesn't search
        the internet, so a model that isn't in the catalog is never suggested."""
        plan, ollama = self._compute_upgrade_plan()
        if plan is None:
            self.emit("upgrade_plan", ok=False, message=ollama)
            if say:
                self.emit("system_text", text=ollama)
            return
        payload = {
            "upgrades": [{"old": u.old, "new": u.new.name, "modalities": u.modalities, "disk_gb": u.new.disk_gb, "why": u.why, "repin": u.repin} for u in plan.upgrades],
            "skipped": plan.skipped,
            "remove": plan.remove, "unused_own": plan.unused_own,
            "download_gb": plan.download_gb, "freed_gb": plan.freed_gb, "blocked": plan.blocked, "empty": plan.empty,
        }
        self.emit("upgrade_plan", ok=True, **payload)
        if not say:
            return
        if plan.blocked:
            self.emit("system_text", text=f"A better model fits, but the upgrade {plan.blocked}. Free some disk space and check again.")
        if plan.empty and not plan.unused_own:
            self.emit("system_text", text="Your local models are already the best fit for this machine.")
            return
        lines = ["Upgrade plan:"] + [f"• {line}" for line in plan.summary()]
        if plan.download_gb or plan.freed_gb:
            lines.append(f"Download ~{plan.download_gb:g} GB; frees ~{plan.freed_gb:g} GB afterwards.")
        if plan.unused_own:
            lines.append(f"Not installed by Wednesday and no longer used (left alone): {', '.join(plan.unused_own)}")
        if not plan.empty:
            lines.append("Type `/upgrade now`, or press “Upgrade now” under Models, to do it.")
        self.emit("system_text", text="\n".join(lines))

    def _upgrade_apply(self) -> None:
        """Download every better model first (each goes through the same memory/disk check as any
        download), and only then remove the ones Wednesday installed that nothing uses any more.
        If a download fails, nothing is removed. Removal waits for a quiet moment: a running task may
        still be using an old model."""
        from wednesday import upgrades

        if getattr(self, "_upgrade_running", False):
            return self.emit("upgrade_result", ok=False, message="An upgrade is already running.")
        self._upgrade_running = True
        try:
            plan, ollama = self._compute_upgrade_plan()
            if plan is None:
                return self.emit("upgrade_result", ok=False, message=ollama)
            if plan.blocked:
                return self.emit("upgrade_result", ok=False, message=f"The upgrade {plan.blocked}. Nothing was changed.")
            if plan.empty:
                return self.emit("upgrade_result", ok=True, message="Your local models are already the best fit for this machine.")
            done = []
            for upgrade in plan.upgrades:
                if not self._pull_model(upgrade.new.name, None, ctx="upgrade"):
                    return self.emit("upgrade_result", ok=False, message=f"Upgrade stopped: {upgrade.new.name} couldn't be downloaded. Nothing was removed; your current models still work.")
                upgrades.adopt(upgrade)  # chosen roles move to the new model; other projects switch on their next open
                done.append(f"{', '.join(upgrade.modalities)} now uses {upgrade.new.name} (was {upgrade.old}) from the next task")
            removed, waiting, failed = [], [], []
            keep = upgrades.local_orchestrator()  # checked now: /model may have changed it during a long download
            for name in plan.remove:
                if name in keep:
                    continue
                if self.busy:
                    waiting.append(name)
                    continue
                try:
                    ollama.delete(name)
                except Exception as exc:  # noqa: BLE001 - one failed delete doesn't stop the rest
                    failed.append(f"{name} ({str(exc)[:120]})")
                    continue
                upgrades.unmark(name)
                removed.append(name)
            # check it really happened: what Ollama lists now
            try:
                still = {m["name"] for m in ollama.list_installed()} & set(removed)
            except Exception:  # noqa: BLE001 - can't check; trust the deletes
                still = set()
            for name in sorted(still):
                removed.remove(name)
                failed.append(f"{name} (Ollama still lists it)")
            freed = round(sum(g for n, g in self._sizes_gb(plan).items() if n in removed), 1)
            parts = done + ([f"removed {', '.join(removed)} (~{freed:g} GB freed)"] if removed else [])
            if waiting:
                parts.append(f"left {', '.join(waiting)} in place for now because a task is running; check for upgrades again when it's idle to remove them")
            if failed:
                parts.append(f"couldn't remove {', '.join(failed)}; remove it under Installed models below or with `ollama rm`")
            text = "; ".join(parts)
            self.emit("upgrade_result", ok=not failed, message=text[:1].upper() + text[1:] + ".")  # not .capitalize(): it lowercases "GB" and model names
            self._emit_installed_models()  # the dialog's list shows what is really on disk now
            self._emit_setup_status()
            self._emit_orchestrator_options()
            self._emit_advanced_model()
            self._upgrade_check()
        except Exception as exc:  # noqa: BLE001 - reported, never crashes the reader
            self.emit("upgrade_result", ok=False, message=f"Upgrade failed: {exc}")
        finally:
            self._upgrade_running = False

    # --- live research for models beyond the catalog -----------------------------------------------

    def _research_models(self) -> None:
        """Ask the user's orchestrator to search the web for newer open-weight models, then keep only
        what is real (Ollama registry) and fits this machine. A suggestion, never an automatic swap."""
        from wednesday import catalog, research, upgrades
        from wednesday.workspace import Workspace

        if getattr(self, "_research_running", False):
            return self.emit("research_result", ok=False, message="A research is already running.", suggestions=[], rejected=[])
        self._research_running = True
        try:
            self.emit("research_started", model=self.frontier_model)
            ollama = OllamaBackend()
            if not ollama.is_running():
                return self.emit("research_result", ok=False, message="Ollama isn't running. Open the Ollama app, then research again.", suggestions=[], rejected=[])
            hardware = detect_hardware()
            on_disk = {m["name"]: int(m.get("size") or 0) for m in ollama.list_installed()}
            current = {m: e.name for m, e in catalog.recommendations(hardware, installed=set(on_disk)).items() if e is not None and m in research.TEXT_ROLES}
            if pin := Dispatcher._decision_pin():
                current["decision"] = pin
            hooks = ActivityHooks(
                on_tool=lambda name, summary: self.emit("research_progress", text=f"{name}: {summary}"),
                on_answer_text=lambda text: None,
            )
            task = research.task_text(hardware, set(on_disk), current)
            result = self.run_fn(task, self.frontier_model, cli_provider=self.cli_provider, hooks=hooks, conversation=Conversation(), workspace=Workspace(self.root))
            outcome = research.verify(
                research.parse(result.answer), hardware, set(on_disk), current, upgrades.managed(),
                registry_size=model_fit.registry_size_gb, fit_problem=lambda n: model_fit.download_problem(n, hardware, {k: v / 1e9 for k, v in on_disk.items()}),
            )
            self._record_usage(result.stats)
            self.emit("research_result", ok=True, message=outcome.note, suggestions=[s.as_dict() for s in outcome.suggestions], rejected=outcome.rejected)
        except Exception as exc:  # noqa: BLE001 - reported in the card, never crashes the reader
            message, _ = _friendly_failure(exc, self.frontier_model, self.cli_provider)
            self.emit("research_result", ok=False, message=f"The research failed: {message}", suggestions=[], rejected=[])
        finally:
            self._research_running = False

    def _adopt_researched(self, model: str, modality: str, replace: str | None, delete_old: bool) -> None:
        """Download the researched model (same fit refusal as any download), make it the model for its
        role, and then -- only then -- remove the one it replaces, to give the space back."""

        name = self._normalize_model_name(model)
        if modality not in delegate_target.MODALITIES + ("decision",):
            return self.emit("research_adopted", model=name, ok=False, message=f"{modality!r} isn't a role Wednesday can set.")
        use_as = {"decision": True} if modality == "decision" else {"modality": modality}
        if not self._pull_model(name, use_as, ctx="research"):
            return self.emit("research_adopted", model=name, ok=False, message=f"{name} wasn't adopted; see the message under it. Nothing was removed.")
        message = f"{name} is now the {'Decision' if modality == 'decision' else modality} model, from the next task."
        old = self._normalize_model_name(replace) if replace else None
        if old and old != name:
            message += " " + self._remove_replaced(old, modality, delete_old, new=name)
        self._emit_setup_status()
        self._emit_advanced_model()
        self._emit_installed_models()
        self.emit("research_adopted", model=name, ok=True, message=message)

    def _installed_models_info(self) -> dict:
        """Every model on disk with its size and what it is used for, and whether it may be removed
        (and why not): the LLM Upgrades dialog's Installed models list."""
        from wednesday import catalog, upgrades

        ollama = OllamaBackend()
        if not ollama.is_running():
            return {"ok": False, "message": "Ollama isn't running. Open the Ollama app, then check again.", "models": []}
        try:
            on_disk = {m["name"]: int(m.get("size") or 0) for m in ollama.list_installed()}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "message": f"Couldn't ask Ollama what is installed ({exc}).", "models": []}
        recs = catalog.recommendations(detect_hardware(), installed=set(on_disk))
        managed = upgrades.managed()
        keep = upgrades.local_orchestrator()  # the local planner and a pinned Decision model
        decision = (os.environ.get(config.DECISION_MODEL_ENV_VAR) or "").strip()
        rows = []
        for name, size in sorted(on_disk.items(), key=lambda kv: -kv[1]):
            uses, pinned = [], []
            for modality in delegate_target.MODALITIES:
                target = delegate_target.get(modality)
                if target.kind == "ollama" and target.model == name:
                    uses.append(modality)
                    pinned.append(modality)
                elif target.kind == "auto" and recs.get(modality) is not None and recs[modality].name == name:
                    uses.append(f"{modality} (automatic)")
            blocked = None
            if name in keep and name != decision:
                uses.insert(0, "planner")
                blocked = "It's your local planner. Choose a different planner model first."
            elif name == decision:
                uses.append("decision")
                blocked = "It's your Decision model. Change the Decision row first."
            elif pinned:
                blocked = f"You chose it for {', '.join(pinned)}. Change that first (Models → Change)."
            rows.append({"name": name, "size_gb": round(size / 1e9, 1), "uses": uses, "managed": name in managed, "blocked": blocked})
        return {"ok": True, "message": "", "models": rows}

    @staticmethod
    def _sizes_gb(plan) -> dict[str, float]:
        try:
            return {n: g for n, g in getattr(plan, "sizes_gb", {}).items()}
        except Exception:  # noqa: BLE001
            return {}

    def _emit_installed_models(self) -> None:
        try:
            info = self._installed_models_info()
        except Exception as exc:  # noqa: BLE001 - a panel refresh must never fail the backend
            info = {"ok": False, "message": str(exc)[:200], "models": []}
        self.emit("installed_models", **info)

    def _delete_model(self, name: str) -> None:
        """Remove a downloaded model to free disk space, when asked to by name. Refused while a task is
        running (it may be using the model) and for a model the planner, the Decision row or a role
        you chose depends on -- those are changed first. A model the automatic choice uses can go: the
        role then uses another installed model (or asks to download one next time)."""
        from wednesday import upgrades

        def done(ok: bool, message: str) -> None:
            self.emit("delete_result", model=name, ok=ok, message=message)
            self.emit("system_text", text=("✓ " if ok else "") + message)
            self._emit_installed_models()
            if ok:
                self._emit_setup_status()
                self._emit_advanced_model()
                self._upgrade_check()

        if not name:
            return done(False, "No model was named.")
        if self.busy:
            return done(False, f"{name} wasn't removed: a task is running and may be using it. Try again when it finishes.")
        info = self._installed_models_info()
        row = next((r for r in info.get("models", []) if r["name"] == name), None)
        if row is None:
            return done(False, info.get("message") or f"{name} isn't installed.")
        if row["blocked"]:
            return done(False, f"{name} wasn't removed. {row['blocked']}")
        try:
            OllamaBackend().delete(name)
        except Exception as exc:  # noqa: BLE001
            return done(False, f"Couldn't remove {name}: {exc}")
        upgrades.unmark(name)
        auto = [u.replace(" (automatic)", "") for u in row["uses"] if u.endswith("(automatic)")]
        after = f" {', '.join(auto).capitalize()} will use another installed model from the next task." if auto else ""
        done(True, f"Removed {name}, freeing ~{row['size_gb']:g} GB.{after}")

    def _remove_replaced(self, old: str, modality: str, allowed: bool, new: str = "") -> str:
        """Delete the model that was replaced, unless it is still needed. Returns what happened."""
        from wednesday import upgrades

        if not allowed:
            return f"{old} was left installed (you didn't ask to remove it)."
        if old in upgrades.local_orchestrator():
            return f"{old} is your local orchestrator, so it stays."
        if self.busy:
            # A running task may be using it: remove it the moment the task is over, by itself.
            def later() -> None:
                import time as _time

                deadline = _time.monotonic() + DEFERRED_REMOVAL_SECONDS
                while self.busy and _time.monotonic() < deadline:
                    _time.sleep(3)
                if self.busy:
                    return self.emit("system_text", text=f"{old} is still installed (a task kept running). Remove it under File → LLM Upgrades when it's done.")
                text = self._remove_replaced(old, modality, True, new)
                if text:
                    self.emit("system_text", text=text)
                self._emit_installed_models()

            threading.Thread(target=later, daemon=True).start()
            return f"{old} will be removed as soon as the current task finishes."
        ollama = OllamaBackend()
        try:
            on_disk = {m["name"]: int(m.get("size") or 0) for m in ollama.list_installed()}
        except Exception:  # noqa: BLE001
            return f"{old} stays (couldn't ask Ollama what is installed)."
        if old not in on_disk:
            return ""
        # Another role pinned to it moves to the new model too (asked for: replace it everywhere, and
        # projects still naming it switch on their next open); a role on 'auto' picks again by itself.
        new = new or (delegate_target.get(modality).model if delegate_target.get(modality).kind == "ollama" else None)
        moved = []
        if new:
            for other in delegate_target.MODALITIES:
                target = delegate_target.get(other)
                if other != modality and target.kind == "ollama" and target.model == old:
                    delegate_target.set_target(other, delegate_target.DelegateTarget(kind="ollama", model=new))
                    moved.append(other)
            upgrades.record_replacement(old, new)
        try:
            ollama.delete(old)
        except Exception as exc:  # noqa: BLE001
            return f"Couldn't remove {old}: {exc}"
        upgrades.unmark(old)
        also = f" {', '.join(moved).capitalize()} moved to {new} too." if moved else ""
        return f"Removed {old}, freeing ~{on_disk[old] / 1e9:.1f} GB.{also}"

    def handle_upgrade_command(self, arg: str = "") -> None:
        if arg.strip().lower() in ("research", "online", "web"):
            self.emit("system_text", text="Researching newer open-weight models on the web with your orchestrator (this uses it for a few steps)…")
            threading.Thread(target=self._research_models, daemon=True).start()
        elif arg.strip().lower() in ("now", "apply", "go"):
            self.emit("system_text", text="Upgrading local models… downloads show under Models.")
            threading.Thread(target=self._upgrade_apply, daemon=True).start()
        else:
            self.emit("system_text", text="Checking whether a better open-weight model fits this machine…")
            threading.Thread(target=self._upgrade_check, args=(True,), daemon=True).start()

    def _finish_project_setup(self) -> None:
        """Save the models chosen on the setup screen to this project's own file
        (.wednesday/models.json), so the folder opens straight to chat next time."""
        project_models.save({})
        self._emit_advanced_model()

    def _adopt_project_models(self) -> None:
        """Apply this folder's saved models (.wednesday/models.json) and send
        later changes to it. The orchestrator it names becomes this session's
        unless one was given on the command line."""
        from wednesday import cli

        if project_models.activate(self.root) and not self._model_explicit:
            model = os.environ.get(config.FRONTIER_MODEL_ENV_VAR)
            if model:
                self.frontier_model = model
                self.cli_provider = cli._cli_provider_for(model, explicit=False)

    def _announce_replacements(self) -> None:
        """Say which models this project was switched to because an upgrade replaced the old ones."""
        changes = list(project_models.last_replacements)
        project_models.last_replacements = []
        if changes:
            lines = "; ".join(f"{role}: {old} → {new}" for role, old, new in changes)
            self.emit("system_text", text=f"An upgrade replaced models this project used, so it now uses the newer ones ({lines}).")

    def _emit_advanced_model(self) -> None:
        self.emit("advanced_model", targets=_advanced_model_snapshot(), source=project_models.source())
        self._emit_decision()

    def _emit_decision(self) -> None:
        """The Decision model (the small local model that makes the pass/fail call on delegated work)."""
        pinned = Dispatcher._decision_pin()
        installed = bool(pinned and pinned in (model_fit.installed_sizes() or {}))
        self.emit("decision_model", model=pinned or "auto", installed=installed)

    def _set_decision_model(self, raw: str) -> None:
        """Pick the Decision model from what is installed (or "auto"). A model that isn't on disk is
        downloaded through the usual refusal-checked path instead (`pull_model` with use_as decision)."""
        value = (raw or "").strip()
        if value.lower() in ("", "auto"):
            project_models.save({config.DECISION_MODEL_ENV_VAR: "auto"})
            self._emit_decision()
            return self.emit("decision_result", ok=True, message="The Decision model is automatic: a dedicated judge if one is installed, otherwise another installed local model.")
        name = self._normalize_model_name(value)
        if name not in (model_fit.installed_sizes() or {}):
            return self.emit("decision_result", ok=False, message=f"{name} isn't downloaded. Use “Download & use” to fetch it (it is checked against your machine first).")
        project_models.save({config.DECISION_MODEL_ENV_VAR: name})
        self._emit_decision()
        self.emit("decision_result", ok=True, message=f"{name} now makes the pass/fail call on delegated work, from the next task.")

    def _switch_orchestrator(self, model: str) -> str | None:
        """Make `model` this project's orchestrator, the way `/model` does in
        the terminal: a pick from the list saves its auth method + provider
        with it (a model from a different provider than the last one must not
        keep routing through the old provider's CLI login), the choice goes
        into the project's models file, and the run path follows. Returns why
        it was refused (a local model too big for this machine's memory or
        disk) with nothing changed, or None."""
        from wednesday import cli

        if model.startswith(local_transport.PREFIXES):
            name = local_transport.model_name(model)
            if why := model_fit.selection_problem(name):
                return f"Can't use {name} as the orchestrator: {why}. Nothing was changed."
        try:
            match = next((auth for m, _label, auth in cli._model_choices() if m == model), None)
        except Exception:  # noqa: BLE001
            match = None
        auth = match if match is not None else _auth_for_typed_model(model)
        project_models.save({config.FRONTIER_MODEL_ENV_VAR: model, **(auth or {})})
        self.frontier_model = model
        self.cli_provider = cli._cli_provider_for(model, explicit=auth is None)
        return None

    def handle_model_command(self, arg: str):
        if not arg:
            self.emit("model", model=self.frontier_model)
            self.emit("system_text", text=f"The orchestrator (plans and checks the work) is {self.frontier_model}. Switch with /model <id>, or use Models → Change models…")
        else:
            model = arg.strip()
            if not model:
                self.emit("error", message="Model cannot be empty.")
            else:
                if problem := self._switch_orchestrator(model):
                    self.emit("error", message=problem)
                else:
                    self.emit("system_text", text=f"Switched the orchestrator to {self.frontier_model}. It applies from the next task.")
                self.emit("model", model=self.frontier_model)

    def handle_advanced_model_command(self, arg: str):
        parts = arg.strip().split(None, 1)
        if not parts:
            self._emit_advanced_model()
            self.emit("system_text", text=self._advanced_model_text())
            return
        modality = parts[0].lower()
        if len(parts) == 1:
            if modality not in delegate_target.ALL_MODALITIES:
                self.emit("error", message=f"Unknown task type: {modality}. Use coding, docs, general, image, or video.")
                return
            self._emit_advanced_model()
            self.emit("system_text", text=f"{modality}: {_advanced_model_snapshot()[modality]['description']}")
            return
        try:
            delegate_target.apply(modality, parts[1])
        except delegate_target.InvalidTarget as exc:
            self.emit("error", message=str(exc))
            return
        self._emit_advanced_model()
        self.emit("system_text", text=f"{modality} now uses: {_advanced_model_snapshot()[modality]['description']}")

    def _advanced_model_text(self) -> str:
        snap = _advanced_model_snapshot()
        names = {"coding": "Coding", "docs": "Writing & docs", "general": "General", "image": "Images", "video": "Video"}
        return "Models for each kind of work:\n" + "\n".join(f"• {names.get(m, m)}: {v['description']}" for m, v in snap.items()) + "\nChange one with /advanced-model <type> <model|auto>, or Models → Change models…"

    def handle_auto_command(self, arg: str):
        arg = arg.strip().lower()
        if arg == "on":
            self.auto_approve = True
        elif arg == "off":
            self.auto_approve = False
        else:
            # Matches the CLI's `/auto` with no argument: toggle rather than
            # force off, so a bare "/auto" from the GUI behaves the same way.
            self.auto_approve = not self.auto_approve
        self._emit_settings()
        self.emit("system_text", text="Auto-approve is on: file changes and commands go ahead without asking." if self.auto_approve else "Auto-approve is off: you'll be asked before each change or command.")

    def handle_run_command(self, arg: str):
        if not arg.strip():
            self.emit("system_text", text="Usage: /run <what you want done>. Or just type your request without a slash.")
        elif self.busy:
            self.emit("error", message="A run is already in progress.")
        else:
            self._cancel.clear()
            _desktop_stop(False)
            self.emit("run_started", text=arg.strip())
            self._worker = threading.Thread(target=self._run_turn, args=(arg.strip(),), daemon=True)
            self._worker.start()

    def handle_push_command(self, arg: str = "") -> None:
        """`/push [message]`, or "commit and push" typed in the chat: commit and push with the GitHub
        connector. Says how to set it up when it isn't."""
        conn = _connectors()
        if not conn.github_token():
            return self.emit("system_text", text="To commit and push from here, connect GitHub first: click **Connectors** in the top bar, paste a GitHub token, and tick “Use in this project”.")
        if not conn.enabled(self.root, "github"):
            return self.emit("system_text", text="GitHub is connected but not switched on for this project. Click **Connectors** in the top bar and tick “Use in this project”, then ask again.")
        threading.Thread(target=self._connector_upload, args=(arg.strip(), False), daemon=True).start()

    # Still answer when typed (old habits, scripts), but left off /help and the menu: each one duplicates
    # a button or another command (Auto-approve, Change models…, the Plan/Queue panels, /doctor, /models).
    # still answer when typed, but off the menu and /help: /tell is redundant now that any message sent while a
    # task runs reaches it (asked for: "I think we can remove tell functionality")
    HIDDEN_COMMANDS = ("/installed", "/scan", "/auto", "/run", "/summary", "/why", "/stream", "/advanced-model", "/tell")

    def handle_help_command(self, arg: str = "") -> None:
        commands = [
            {"name": "/memory", "description": "Show or clear this folder's memory"},
            {"name": "/scratch", "description": "List or clear this session's scratchpad"},
            {"name": "/queue", "description": "Show or clear the task queue"},
            {"name": "/stop", "description": "Stop the running task"},
            {"name": "/clear, /new", "description": "Start a new session"},
            {"name": "/usage", "description": "Show token usage for the last task and this session"},
            {"name": "/models", "description": "Show the best-fit local model per task type, and what is installed"},
            {"name": "/catalog", "description": "Every open-weight model Wednesday knows, grouped by what it's for (coding, writing & docs, general, decision), which can plan, which fit this machine and which you use"},
            {"name": "/doctor", "description": "Check everything's configured correctly"},
            {"name": "/model <id>", "description": "Show or switch the orchestrator model"},
            {"name": "/push [message]", "description": "Commit every change and push the current branch to GitHub (needs the GitHub connector on for this project); typing “commit and push” does the same"},
            {"name": "/pull", "description": "Bring this branch up to date with GitHub (/pull merge combines it when both sides changed)"},
            {"name": "/upgrade [now|research]", "description": "Check for better open-weight models that fit this machine; `/upgrade now` replaces them, `/upgrade research` searches the web for newer ones"},
            {"name": "/budget <provider> <$|off>", "description": "Show or set a monthly limit for paid image generation"},
            {"name": "/help", "description": "Show this list of commands"},
            {"name": "/compact", "description": "Compact the conversation history"},
            {"name": "/plan on|off", "description": "Propose a plan to approve before anything is built (on by default)"},
            {"name": "/branch <name>", "description": "Create a branch (or switch to one) and work on it, so main isn't touched"},
            {"name": "/btw <question>", "description": "Ask your General model a side question; a running task keeps going"},
            {"name": "/godmode on|off", "description": "Skip every permission prompt for this session (dangerous: deletes and pushes too)"},
            {"name": "/mode general|project", "description": "General: a plain assistant. Project: work on this folder with plans and checks"},
            {"name": "/listen on|off", "description": "Listen mode: say “Wednesday” and what you want; short replies are read aloud (desktop app)"},
            {"name": "/control on|off", "description": "Let Wednesday work this computer's apps (every click and typing is still asked about)"},
        ]
        self.emit("command_help", commands=commands)

    def handle_compact_command(self):
        if self.busy:
            self.emit("error", message="A run is already in progress.")
        else:
            try:
                before_messages = len(self.conversation.messages)
                dispatcher = Dispatcher(detect_hardware(), installed=_installed_model_names(OllamaBackend()), hooks=self._hooks())
                changed = memory.compact(self.conversation, dispatcher, root=self.root)
                after_messages = len(self.conversation.messages)
                self.emit("compacted", before_messages=before_messages, after_messages=after_messages, changed=changed, message=f"Conversation history compacted from {before_messages} to {after_messages} turns.")
            except Exception as e:
                self.emit("error", message=str(e))

    def handle_summary_command(self):
        summary = {"memory": self.conversation.memory, "message_count": len(self.conversation.messages), "chars": self.conversation.chars(), "model": self.frontier_model}
        self.emit("summary", **summary)

    def handle_tell_command(self, arg: str):
        """/tell <note>: a note for the running task, read before its next step."""
        arg = arg.strip()
        if not arg:
            self.emit("system_text", text="You don't need /tell: just send your message while a task runs and it reaches "
                                          "the task before its next step (or is queued if it's a new request).")
        elif not self.busy:
            self.emit("system_text", text="No task is running, so there's nothing to tell. Send it as a normal "
                                          "message instead (or use /btw to ask the General model a side question).")
        else:
            self._send_note(arg)

    def handle_btw_command(self, arg: str):
        """/btw <question>: a side question answered by the local General model in parallel, from what is
        already known about the project. It never touches the running task or the conversation."""
        question = arg.strip()
        if not question:
            self.emit("system_text", text="Type /btw followed by a question, e.g. “/btw which test command do we use?”. "
                                          "Your General model answers it on the side; a running task keeps going.")
            return
        self.emit("system_text", text=f"btw: asking your General model: {question}")

        def work() -> None:
            from wednesday import general_answer

            try:
                got = general_answer.answer(question, self.conversation, self._local_dispatcher(), force=True)
            except Exception:  # noqa: BLE001 - a side question never breaks anything
                got = None
            if got is None:
                self.emit("system_text", text="btw: your General model couldn't answer that from what it knows (or no local "
                                              "General model is installed). Ask it as a normal message for a full look.")
                return
            text, model, _tokens = got
            self.emit("system_text", text=f"btw ({model}): {text}")

        threading.Thread(target=work, daemon=True).start()

    def handle_why_command(self):
        with self._pending_lock:
            lines = []
            for request_id, (event, decision) in self._pending.items():
                kind, title, detail = self._pending_info[request_id]
                lines.append(f"{kind.capitalize()}: {title} - {detail}")
            lines.append(f"Auto-approve is {'on' if self.auto_approve else 'off'}")
            self.emit("why", lines=lines)

    def handle_godmode_command(self, arg: str):
        """/godmode [on|off]: "dangerously skip permissions" for this session. Never saved. Bare: switch."""
        arg = arg.strip().lower()
        if arg not in ("on", "off", ""):
            self.emit("error", message="Usage: /godmode on or /godmode off.")
            return
        if not arg:
            arg = "off" if approvals.god_mode() else "on"  # a bare /godmode switches it, like /auto
        if arg:
            approvals.set_god_mode(arg == "on")
            if arg == "on" and self._pending:
                with self._pending_lock:
                    waiting = [(rid, info[0]) for rid, info in self._pending_info.items()]
                for request_id, kind in waiting:
                    if kind not in approvals.ALWAYS_ASKED:  # a desktop click still waits for the person
                        self._resolve(request_id, "approve")
        on = approvals.god_mode()
        self.emit("god_mode", enabled=on)
        self.emit("system_text", text=approvals.GOD_WARNING if on else
                  "GodMode is off: changes, commands, deletes and pushes are asked about again (Auto-approve still applies if it's on).")

    def handle_control_command(self, arg: str = "", say: bool = True):
        """/control [on|off]: let Wednesday work this computer's desktop (see computer/). Saved for this
        user, off by default. Bare: say whether it's on and what it still needs."""
        from wednesday import computer

        arg = arg.strip().lower()
        if arg not in ("", "on", "off", "status"):
            self.emit("error", message="Usage: /control on, /control off, or /control to see where it stands.")
            return
        if arg in ("on", "off"):
            if arg == "on" and not computer.supported():
                self.emit("system_text", text="Desktop control works on macOS so far; Windows and Linux come later.")
                self._emit_desktop_status()
                return
            computer.set_enabled(arg == "on")
        info = self._emit_desktop_status()
        if not say:
            return
        if not info["enabled"]:
            self.emit("system_text", text="Desktop control is off. /control on lets Wednesday open apps, look at the "
                                          "front window, scroll, and -- each time you allow it -- click and type there.")
        elif info.get("problem"):
            self.emit("system_text", text=f"Desktop control is on, but: {info['problem']}")
        else:
            self.emit("system_text", text="Desktop control is on. Ask for things like “open Safari and search for pink "
                                          "cameras”. Every click, typed text and shortcut is shown to you first (Allow once), "
                                          "even in GodMode; Stop, or moving the mouse, stops it.")

    def handle_mode_command(self, arg: str = "", say: bool = True):
        """/mode general|project. General: a plain assistant, like a chat (no plan step, no project brief,
        checks, goal or AGENTS.md). Project: the coding harness for this folder. Takes effect from the next
        message; refused while a task runs."""
        arg = arg.strip().lower()
        if arg not in config.MODES:
            self.emit("system_text", text=f"Mode: {self.mode}. /mode general for a plain assistant, /mode project to work on this folder.")
            return
        if self.busy:
            self.emit("error", message="The mode can change once the current task is done.")
            return
        self.mode = self.conversation.mode = arg
        self._plan_pending = False
        self.emit("mode", mode=self.mode)
        self._emit_settings()
        if say:
            self.emit("system_text", text="General mode: ask anything; no plans or project checks." if arg == "general"
                      else "Project mode: working on this folder, with plans and checks.")

    def handle_listen_command(self, arg: str = ""):
        """/listen on|off: listen mode lives in the app (the microphone is the window's); this tells it."""
        arg = arg.strip().lower()
        if arg not in ("on", "off"):
            self.emit("system_text", text="Listen mode: /listen on (or say “listen mode on”), then say “Wednesday” and "
                                          "what you want. /listen off, “listen mode off”, or the Listening badge turns it off.")
            return
        self.emit("listen_mode", enabled=arg == "on")
        self.emit("system_text", text="Listen mode on: say “Wednesday”, then what you want. Approvals stay click-only."
                  if arg == "on" else "Listen mode off.")

    def _emit_desktop_status(self) -> dict:
        from wednesday import computer

        info = computer.status()
        self.emit("desktop_status", **info)
        return info

    def handle_plan_command(self, arg: str):
        arg = arg.strip().lower()
        if arg in ("on", "off"):
            self.plan_first = arg == "on"
            if not self.plan_first:
                self._plan_pending = False
        elif arg:
            self.emit("error", message="Usage: /plan on or /plan off.")
            return
        self.emit("plan_mode", enabled=self.plan_first)
        self.emit("system_text", text=(
            "Plan first is on: for anything that changes your project, a plan is proposed and waits for your approval before anything is built, even with Auto-approve on."
            if self.plan_first else "Plan first is off: requests are carried out straight away."
        ))

    def handle_stream_command(self, arg: str):
        if not arg:
            self.stream_output = not self.stream_output
        elif arg.lower() == "on":
            self.stream_output = True
        elif arg.lower() == "off":
            self.stream_output = False
        self._emit_settings()
        self.emit("system_text", text="Streaming is on: local model output is shown as it is written." if self.stream_output else "Streaming is off.")

    def serve_forever(self) -> None:
        self.emit("ready", version=__version__, root=str(self.root), model=self.frontier_model, auto_approve=self.auto_approve, scratchpad=str(self.scratch_root), stream_output=self.stream_output, plan_first=self.plan_first, mode=self.mode, chat=self.root == config.chat_dir())
        if not self.trusted:
            self.emit("trust_required", folder=str(self.root))
        else:
            self._announce_replacements()
        try:
            for line in self.inp:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    self.emit("error", message=f"Invalid JSON: {line}")
                    continue
                if not isinstance(msg, dict):
                    self.emit("error", message="Each message must be a JSON object.")
                    continue
                if not self.handle(msg):
                    break
        finally:
            self.close()

    def close(self) -> None:
        self._cancel.set()
        _desktop_stop(True)
        self._decline_all_pending()
        if self._worker is not None:
            self._worker.join(timeout=5)
        self._save_memory_at_exit()
        if self._scratchpad is not None:
            self._scratchpad.remove()
            self._scratchpad = None

    def _save_memory_at_exit(self) -> None:
        """Mirrors cli.py's `_save_memory_at_exit()` -- the desktop app has
        no `/exit`, so this is the only place a session ends. Before this,
        switching folders (or quitting) just killed the backend process
        outright (lib.rs's `kill_session()` writes `{"type": "shutdown"}`
        then kills the child), so even the one piece of cross-session state
        the CLI gives a folder -- the condensed session note and remembered
        facts, see memory.py -- was silently lost every time, on top of the
        raw chat transcript that was never going to survive a process restart
        anyway (see Conversation's own docstring: no cross-run persistence
        by design). Reported as "when I switch folders the chats are
        completely lost" -- this at least means the *next* time you open
        that folder, the orchestrator still has last session's summary and
        anything it was told to remember, same as ending a terminal session
        with /exit already gave the CLI.
        """
        try:
            if not any(m.get("role") == "user" for m in self.conversation.messages[1:]):
                return
            dispatcher = Dispatcher(detect_hardware(), installed=_installed_model_names(OllamaBackend()), hooks=self._hooks())
            if memory.keeper(dispatcher) is None:
                return
            memory.extract_facts(self.conversation, dispatcher, self.root, self._hooks())
            memory.compact(self.conversation, dispatcher, self._hooks(), keep_recent_turns=0, root=self.root)
        except Exception:  # noqa: BLE001 - best-effort only; never block shutdown over this
            pass

def serve_stdio(root: Path, frontier_model: str, cli_provider: str | None = None, auto_approve: bool = False, stream_output: bool = False, model_explicit: bool = False, mode: str = "project") -> None:
    real_stdout = sys.stdout
    sys.stdout = sys.stderr
    trust.forget_missing()  # deleted project folders don't stay on the trusted list
    # One backend per project folder: a second window on the same folder is told so instead of
    # sharing (and corrupting) its memory and settings. The lock is released when this process ends.
    try:
        _project_lock = locks.acquire_project(root)
    except locks.ProjectBusy as busy:
        real_stdout.write(json.dumps({"type": "project_busy", "folder": str(root), "pid": busy.owner.get("pid"), "message": str(busy)}) + "\n")
        real_stdout.flush()
        sys.stdout = real_stdout
        return
    try:
        server = StdioServer(root, frontier_model, cli_provider, out=real_stdout, inp=sys.stdin, auto_approve=auto_approve, stream_output=stream_output, model_explicit=model_explicit, mode=mode)
        server.serve_forever()
    finally:
        sys.stdout = real_stdout
        try:  # the window closed: free the memory now rather than in 30 minutes
            from wednesday.backends import ollama as _ollama
            _ollama.release_models("0")
        except Exception:  # noqa: BLE001, S110
            pass
