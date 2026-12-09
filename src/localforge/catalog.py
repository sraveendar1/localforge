"""Static rules + curated catalog: picks the best-fitting local model for a
task's modality given the detected hardware. See catalog_data.yaml for the
model list.

"Fits" means the model can run *while the machine stays usable*, not just
that its file is smaller than RAM (reported: pick the right balance and
keep system performance in mind). A running model needs its weights, a
context cache that grows with the context window localforge asks for, and
some overhead -- and the OS and the user's apps need room too. Among models
that fit, the pick is balanced: the best quality that still generates at a
comfortable speed (MIN_TOKENS_PER_SECOND), estimated from the machine's
memory bandwidth, since generating each token reads the model's active
weights once.
"""

from __future__ import annotations

from importlib import resources

import yaml
from pydantic import BaseModel

from localforge.hardware import HardwareProfile


class ModelEntry(BaseModel):
    name: str
    modality: str
    runtime: str
    min_vram_gb: float
    min_ram_gb: float
    disk_gb: float  # approximate download size
    quality_tier: int
    # Context (KV) cache per 8k tokens of context window, GB, from the
    # model's architecture. 0 = unknown: estimated from its size.
    kv_gb_per_8k: float = 0.0
    # Weights read per generated token, GB: the whole model for a dense one,
    # far less for a mixture-of-experts. None = the whole download.
    active_gb: float | None = None
    # Set only for a synthetic entry representing an "advanced" cloud
    # delegate target (runtime "api"/"cli"; see delegate_target.py and
    # tools.Dispatcher.resolve()) -- which provider's API key/CLI login to
    # use. None for every real catalog entry.
    provider: str | None = None


class NoFittingModelError(RuntimeError):
    """Raised when no catalog entry for a modality fits the detected hardware."""


def load_catalog() -> list[ModelEntry]:
    data = yaml.safe_load(resources.files("localforge").joinpath("catalog_data.yaml").read_text())
    return [ModelEntry(**m) for m in data["models"]]


# --- memory and speed -----------------------------------------------------------

# Kept free for the OS and the user's own apps: the larger of these.
SYSTEM_RESERVE_GB = 4.0
SYSTEM_RESERVE_FRACTION = 0.25
GPU_USABLE_FRACTION = 0.9  # drivers and the display need some VRAM
RUNTIME_OVERHEAD_GB = 0.5  # Ollama's own buffers per loaded model
WEIGHTS_IN_MEMORY = 1.1  # a loaded model is a little bigger than its download
# Balanced: the best model that still writes at least this fast. Below it a
# file takes minutes and the machine is busy the whole time.
MIN_TOKENS_PER_SECOND = 15
BANDWIDTH_EFFICIENCY = 0.75  # real generation reaches ~75% of peak bandwidth
# Typical bandwidth (GB/s) when the exact chip isn't known.
TYPICAL_BANDWIDTH = {"cuda": 300.0, "metal": 100.0, "rocm": 300.0, "cpu": 50.0}


def _context_sizes() -> list[int]:
    """Context windows a model may be given, largest first: max_context()
    halved down to the smallest window localforge uses."""
    from localforge.backends.ollama import MIN_NUM_CTX, max_context

    sizes, size = [], max_context()
    while size >= MIN_NUM_CTX:
        sizes.append(size)
        size //= 2
    return sizes or [MIN_NUM_CTX]


def running_gb(entry: ModelEntry, context_tokens: int | None = None) -> float:
    """Memory the model takes while running with a `context_tokens` window
    (Ollama allocates the whole window up front). Defaults to the smallest
    window, i.e. the least the model can run with."""
    context_tokens = context_tokens if context_tokens is not None else _context_sizes()[-1]
    kv_per_8k = entry.kv_gb_per_8k or entry.disk_gb * 0.1
    return entry.disk_gb * WEIGHTS_IN_MEMORY + kv_per_8k * context_tokens / 8192 + RUNTIME_OVERHEAD_GB


def ram_budget_gb(hw: HardwareProfile) -> float:
    """RAM a model may use while the OS and the user's apps keep theirs."""
    return max(0.0, hw.ram_gb - max(SYSTEM_RESERVE_GB, hw.ram_gb * SYSTEM_RESERVE_FRACTION))


def resident_capacity_gb(hw: HardwareProfile) -> float:
    """Memory all loaded models together may use: unified memory on Apple
    Silicon (the GPU's share of the same RAM), otherwise VRAM plus spare RAM
    -- a model that doesn't fit on the GPU runs from system RAM."""
    if any(g.backend == "metal" for g in hw.gpus):
        return min(hw.total_vram_gb * GPU_USABLE_FRACTION, ram_budget_gb(hw))
    return hw.total_vram_gb * GPU_USABLE_FRACTION + ram_budget_gb(hw)


def _placement(entry: ModelEntry, hw: HardwareProfile, context_tokens: int | None = None) -> str | None:
    """Where the model would run: "gpu", "cpu", or None if it doesn't fit.
    Apple Silicon's GPU shares RAM, so both limits apply there. A model
    split between VRAM and RAM runs at CPU speed, so it counts as "cpu"."""
    need = running_gb(entry, context_tokens)
    metal = any(g.backend == "metal" for g in hw.gpus)
    if hw.gpus and need <= hw.total_vram_gb * GPU_USABLE_FRACTION and (not metal or need <= ram_budget_gb(hw)):
        return "gpu"
    if not metal and need <= ram_budget_gb(hw):
        return "cpu"
    return None


def context_limit(entry: ModelEntry, hw: HardwareProfile) -> int | None:
    """The largest context window this model can run with here while the
    machine stays usable, or None if it can't run even with the smallest.
    A 12B model on a 16 GB Mac gets 8k rather than being ruled out -- or
    being given 32k and pushing the machine into swap."""
    for size in _context_sizes():
        if _placement(entry, hw, size) is not None:
            return size
    return None


def tokens_per_second(entry: ModelEntry, hw: HardwareProfile) -> float:
    """Rough generation speed: each token reads the active weights once."""
    placement = _placement(entry, hw)
    if placement == "gpu":
        bandwidth = hw.memory_bandwidth_gbps or TYPICAL_BANDWIDTH.get(hw.gpus[0].backend, 100.0)
    else:
        metal = any(g.backend == "metal" for g in hw.gpus)
        bandwidth = (hw.memory_bandwidth_gbps if metal or not hw.gpus else None) or TYPICAL_BANDWIDTH["cpu"]
    active = entry.active_gb or entry.disk_gb
    return bandwidth * BANDWIDTH_EFFICIENCY / max(active, 0.1)


def balanced_pick(entries: list[ModelEntry], hw: HardwareProfile) -> ModelEntry:
    """The best quality among models fast enough to be comfortable; if none
    is, the fastest one. Ties go to the smaller model."""
    fast = [e for e in entries if tokens_per_second(e, hw) >= MIN_TOKENS_PER_SECOND]
    if fast:
        return max(fast, key=lambda e: (e.quality_tier, context_limit(e, hw) or 0, -e.disk_gb))
    return max(entries, key=lambda e: tokens_per_second(e, hw))


# --- fitting --------------------------------------------------------------------


def _fits(entry: ModelEntry, hw: HardwareProfile, installed: set[str] | None = None) -> bool:
    if hw.ram_gb < entry.min_ram_gb:
        return False
    # Free disk only matters for a download. An installed model needs none --
    # counting its size again would reject it right after it was pulled
    # (seen on a 16 GB Mac left with 5.8 GB free by a 9 GB model).
    already_on_disk = installed is not None and entry.name in installed
    if not already_on_disk and hw.free_disk_gb < entry.disk_gb:
        return False
    if entry.runtime != "ollama":
        # Image/video runtimes aren't sized by running_gb(); keep the plain minimums.
        return entry.min_vram_gb == 0 or hw.total_vram_gb >= entry.min_vram_gb
    return _placement(entry, hw) is not None


def fit_problem(entry: ModelEntry, hw: HardwareProfile, installed: set[str] | None = None) -> str | None:
    """Why `entry` can't be used on this machine, in plain words, or None if
    it can. The same limits as _fits(), but saying which one is the problem
    (memory, or disk for a download) so a choice can be refused with a
    reason instead of failing later or swapping the machine to a crawl.

    `installed` (Ollama tags on disk) decides whether disk matters: an
    installed model needs none. When it isn't known (None), disk isn't judged
    -- wrongly refusing a model that's already there is worse than not
    warning about a download.
    """
    if entry.runtime != "ollama":
        return None  # cloud and image/video runtimes aren't sized against this machine
    problems = []
    need = running_gb(entry)
    if hw.ram_gb < entry.min_ram_gb or _placement(entry, hw) is None:
        if any(g.backend == "metal" for g in hw.gpus):
            room = min(hw.total_vram_gb * GPU_USABLE_FRACTION, ram_budget_gb(hw))
            what = f"{hw.ram_gb:g} GB of memory (shared with the GPU)"
        elif hw.gpus:
            room = hw.total_vram_gb * GPU_USABLE_FRACTION + ram_budget_gb(hw)
            what = f"{hw.total_vram_gb:g} GB of GPU memory and {hw.ram_gb:g} GB of RAM"
        else:
            room = ram_budget_gb(hw)
            what = f"{hw.ram_gb:g} GB of RAM"
        problems.append(
            f"it needs about {need:.1f} GB of memory to run (even with the smallest context window), but this machine "
            f"has {what}, and a model can use about {room:.1f} GB of that while leaving room for the system and your apps"
        )
    on_disk = installed is not None and entry.name in installed
    if installed is not None and not on_disk and hw.free_disk_gb < entry.disk_gb:
        problems.append(
            f"it isn't downloaded, and the download is about {entry.disk_gb:g} GB but only {hw.free_disk_gb:g} GB of disk is free"
        )
    return "; and ".join(problems) if problems else None


def candidates(
    modality: str,
    hardware: HardwareProfile,
    catalog: list[ModelEntry] | None = None,
    installed: set[str] | None = None,
) -> list[ModelEntry]:
    """All catalog models for `modality` that fit `hardware` (RAM/VRAM, and
    free disk unless the model is already in `installed`).
    """
    catalog = catalog if catalog is not None else load_catalog()
    return [m for m in catalog if m.modality == modality and _fits(m, hardware, installed)]


def best_match(
    modality: str,
    hardware: HardwareProfile,
    catalog: list[ModelEntry] | None = None,
    installed: set[str] | None = None,
) -> ModelEntry:
    """Return the best model for `modality` that fits `hardware`.

    `installed`, if given, is the set of exact Ollama tag names already
    present on disk (see `OllamaBackend.list_installed()`). If any
    already-installed model fits, it's preferred over the theoretically
    "best" catalog entry -- reusing what's already there needs no download
    at all, whereas the highest quality_tier pick might trigger a
    multi-GB pull for a marginal quality difference. Falls back to the
    highest quality_tier fitting entry, installed or not, exactly as
    before, when nothing installed fits (or `installed` isn't given).
    """
    fitting = candidates(modality, hardware, catalog, installed)
    if not fitting:
        raise NoFittingModelError(
            f"No catalog model for modality={modality!r} fits this machine "
            f"(RAM={hardware.ram_gb}GB, VRAM={hardware.total_vram_gb}GB, "
            f"free disk={hardware.free_disk_gb}GB). Try a smaller quality tier, "
            "free up disk space, or add more hardware."
        )
    if installed:
        already_have = [m for m in fitting if m.name in installed]
        if already_have:
            return max(already_have, key=lambda m: m.quality_tier)
    return balanced_pick(fitting, hardware)


# Modalities that exist in the catalog purely for internal resolution
# (tools.Dispatcher.judge()) and are never part of the ordinary
# recommend/setup/upgrade flow: never suggested, never auto-pulled, never
# spend a frontier tool-call deciding on (there's exactly one candidate
# anyway). Left out here rather than filtered per call site, so nothing
# downstream (setup's plan+pull, `localforge models`, /upgrade, the
# advisor) has to remember to exclude it -- get it wrong once and setup
# would print a "download" plan for it and then actually pull it, silently
# breaking the "never downloaded automatically" guarantee.
INTERNAL_MODALITIES = frozenset({"judge"})


def recommendations(
    hardware: HardwareProfile,
    catalog: list[ModelEntry] | None = None,
    installed: set[str] | None = None,
) -> dict[str, ModelEntry | None]:
    """Best-fit model per modality present in the catalog (excluding
    INTERNAL_MODALITIES), or None if nothing fits. See `best_match()` for
    what `installed` does.
    """
    catalog = catalog if catalog is not None else load_catalog()
    modalities = {m.modality for m in catalog} - INTERNAL_MODALITIES
    result: dict[str, ModelEntry | None] = {}
    for modality in sorted(modalities):
        try:
            result[modality] = best_match(modality, hardware, catalog, installed=installed)
        except NoFittingModelError:
            result[modality] = None
    return share_text_model(result, hardware, installed, catalog=catalog)


TEXT_MODALITIES = ("coding", "docs", "general")


def _role_options(modality: str, pick: ModelEntry, hw: HardwareProfile, fallback: ModelEntry,
                  installed: set[str] | None, catalog: list[ModelEntry] | None) -> list[ModelEntry]:
    """The models that may do `modality`: its own pick, plus smaller ones made for the role that are
    comfortable to run and not much weaker than the model they'd otherwise share with (at most two
    quality tiers below, never the weakest tier). At run time (`installed` given) only installed ones."""
    try:
        others = candidates(modality, hw, catalog)
    except Exception:  # noqa: BLE001
        others = []
    floor = max(fallback.quality_tier - 2, 1)
    options = [pick] + [
        e for e in others
        if e.name != pick.name and e.quality_tier >= floor and tokens_per_second(e, hw) >= MIN_TOKENS_PER_SECOND
        and (installed is None or e.name in installed)
    ]
    return options


def share_text_model(
    picks: dict[str, ModelEntry | None], hw: HardwareProfile, installed: set[str] | None = None,
    planner: ModelEntry | None = None, share_installed: bool = False, also_loaded: tuple = (),
    catalog: list[ModelEntry] | None = None, downloads_ok: bool = False,
) -> dict[str, ModelEntry | None]:
    """The text models picked must fit in memory *together*, or every switch
    between coding, docs and general work unloads one model and loads another
    (tens of seconds for a 20 GB model). Where they don't, the coding pick
    does that work too (a coder writes docs and summaries well enough).

    Counted as a set, not in pairs: a 64 GB Mac used to get qwen3-coder:30b,
    mistral-small3.2:24b and gemma3:27b -- each pair fitted, all three
    (~61 GB) didn't, so they kept evicting each other (reported: "I don't see
    a big performance change with the new Mac"). For setup and upgrades
    (what to keep on disk) an installed pick is left alone; at run time
    (`share_installed`, tools.Dispatcher) it's shared too, but only with a
    model that's installed as well, so this never downloads.

    `planner` is a local orchestrator: it stays loaded for the whole task, so
    it's counted first, and it's the one that takes over a role that doesn't
    fit (it's in memory already). `also_loaded` are other models that will be
    in memory too (writers the user pinned): counted, never replaced."""
    coder = picks.get("coding")
    if coder is None:
        return picks
    budget = resident_capacity_gb(hw)
    shared = dict(picks)
    used, loaded = 0.0, set()
    if planner is not None:
        used, loaded = running_gb(planner), {planner.name}
    for extra in also_loaded:
        if extra is not None and extra.name not in loaded:
            used += running_gb(extra)
            loaded.add(extra.name)
    if coder.name not in loaded:
        used += running_gb(coder)
        loaded.add(coder.name)
    fallback = planner or coder
    open_roles: list[str] = []
    for modality in TEXT_MODALITIES:
        other = picks.get(modality)
        if modality == "coding" or other is None:
            continue
        if other.name in loaded:
            continue
        on_disk = installed is not None and other.name in installed
        fallback_on_disk = installed is None or downloads_ok or fallback.name in installed
        if not on_disk or (share_installed and fallback_on_disk):
            open_roles.append(modality)
        else:
            used += running_gb(other)  # kept (no download), and it does take memory
            loaded.add(other.name)
    if not open_roles:
        return shared
    # Each role gets a model made for it (asked for: "different models, the correct accurate model for
    # each of the asks, with the memory sharing"), as long as the set fits in memory together. Picking
    # role by role in order can't trade a smaller docs model for room for a general one, so the few
    # combinations are compared: most roles with their own model, then the best quality, then roles
    # keeping their first pick, then different models, then the least memory. A role that can't have
    # its own model is done by the planner/coder, which is loaded anyway.
    import itertools

    # At run time only installed models may stand in (never a download); when planning what Automatic
    # should download (downloads_ok), any model may, and installed ones win a tie.
    run_installed = installed if share_installed and not downloads_ok else None
    choices = [_role_options(m, picks[m], hw, fallback, run_installed, catalog) + [None] for m in open_roles]
    best, best_score = None, None
    for combo in itertools.product(*choices):
        unique = {e.name: e for e in combo if e is not None and e.name not in loaded}
        memory = sum(running_gb(e) for e in unique.values())
        if used + memory > budget:
            continue
        own = [e for e in combo if e is not None]
        score = (len(own), sum(e.quality_tier for e in own),
                 sum(1 for e in own if installed is not None and e.name in installed),
                 sum(1 for m, e in zip(open_roles, combo) if e is not None and e.name == picks[m].name),
                 len({e.name for e in own}), -memory)
        if best_score is None or score > best_score:
            best, best_score = combo, score
    for modality, choice in zip(open_roles, best or [None] * len(open_roles)):
        shared[modality] = choice if choice is not None else fallback
    return shared
