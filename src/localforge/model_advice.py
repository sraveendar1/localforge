"""Which local model is the best planner here, and plain warnings when a model
someone picks will be slow on this machine or won't fit in memory beside the
others (asked for: "in the automatic selection this recommendation should be
considered, and for the manual selection the user must be warned").

Warnings never refuse anything: refusing is model_fit's job (a model that
can't run at all). These say "it will run, but slowly, and here's why".

Speeds are estimates from memory bandwidth (catalog.tokens_per_second), not
measurements, and the text says "about".
"""

from __future__ import annotations

from localforge import delegate_target
from localforge.catalog import (
    TEXT_MODALITIES,
    ModelEntry,
    NoFittingModelError,
    best_match,
    candidates,
    load_catalog,
    context_limit,
    resident_capacity_gb,
    running_gb,
    share_text_model,
    tokens_per_second,
)
from localforge.hardware import HardwareProfile

# A planner runs at every step and re-reads the whole task each time, so it
# needs to be a lot faster than a writer to feel quick.
PLANNER_COMFORTABLE_TPS = 40
WRITER_COMFORTABLE_TPS = 15
MIN_PLANNER_BILLIONS = 7
FASTER_BY = 1.5  # a speed warning only when a clearly faster choice exists  # local_transport.MIN_RELIABLE_BILLIONS


def _entry(name: str, catalog: list[ModelEntry]) -> ModelEntry | None:
    """The catalog entry for an Ollama tag (any role: sizes and speed are the same)."""
    return next((e for e in catalog if e.name == name and e.runtime == "ollama"), None)


def _billions(name: str) -> float | None:
    from localforge import local_transport

    return local_transport.parameter_billions(f"ollama/{name}")


def planner_candidates(hw: HardwareProfile, installed: set[str] | None = None, catalog: list[ModelEntry] | None = None) -> list[ModelEntry]:
    catalog = catalog if catalog is not None else load_catalog()
    seen: dict[str, ModelEntry] = {}
    for modality in TEXT_MODALITIES:
        for e in candidates(modality, hw, catalog, installed):
            if e.runtime == "ollama" and (b := _billions(e.name)) is not None and b >= MIN_PLANNER_BILLIONS:
                seen.setdefault(e.name, e)
    return list(seen.values())


def recommended_planner(hw: HardwareProfile, installed: set[str] | None = None, catalog: list[ModelEntry] | None = None) -> str | None:
    """The local model that should plan on this machine: big enough to plan reliably, and among
    those, fast first (it runs every step), then quality. An installed one wins over a download
    when it's comfortable too. None when nothing reliable fits."""
    catalog = catalog if catalog is not None else load_catalog()
    options = planner_candidates(hw, installed, catalog)
    if not options:
        return None

    def score(e: ModelEntry) -> tuple:
        # First: it fits in memory beside the writers it would work with (else every step swaps).
        # Judged as if this planner were adopted (installed=None): roles it can take over move to it.
        together = _memory_note([e, *_writers(hw, None, catalog, e).values()], hw) is None
        tps = tokens_per_second(e, hw)
        return (together, tps >= PLANNER_COMFORTABLE_TPS, e.quality_tier, tps)

    best = max(options, key=score)
    if installed:
        mine = [e for e in options if e.name in installed and tokens_per_second(e, hw) >= PLANNER_COMFORTABLE_TPS]
        if mine and max(mine, key=score).quality_tier >= best.quality_tier - 1:
            return max(mine, key=score).name
    return best.name


def _writers(hw: HardwareProfile, installed: set[str] | None, catalog: list[ModelEntry], planner: ModelEntry | None,
             override: tuple[str, str] | None = None) -> dict[str, ModelEntry]:
    """Which model each text role would use: pins as saved (or `override` = (role, model)),
    automatic roles as the dispatcher would resolve them."""
    picks: dict[str, ModelEntry | None] = {}
    pinned: dict[str, ModelEntry] = {}
    for modality in TEXT_MODALITIES:
        name = override[1] if override and override[0] == modality else None
        target = delegate_target.get(modality)
        if name is None and target.kind == "ollama":
            name = target.model
        if name is not None:
            if (e := _entry(name, catalog)) is not None:
                pinned[modality] = e
            continue
        if target.kind != "auto" and not (override and override[0] == modality):
            continue  # a paid writer: uses no memory here
        try:
            picks[modality] = best_match(modality, hw, catalog, installed=installed)
        except NoFittingModelError:
            picks[modality] = None
    if picks.get("coding") is None and "coding" in pinned:
        picks["coding"] = pinned["coding"]
    shared = share_text_model(picks, hw, installed, planner=planner, share_installed=True,
                              also_loaded=tuple(pinned.values()), catalog=catalog) if picks.get("coding") else picks
    result = {m: e for m, e in shared.items() if e is not None}
    result.update(pinned)
    return result


def _sentence(notes: list[str]) -> str:
    text = "; ".join(notes)
    return text[:1].upper() + text[1:] + "."  # not .capitalize(): it lowercases "GB" and model names


def _memory_note(models: list[ModelEntry], hw: HardwareProfile) -> str | None:
    distinct = {e.name: e for e in models}
    need = sum(running_gb(e) for e in distinct.values())
    room = resident_capacity_gb(hw)
    if len(distinct) < 2 or need <= room:
        return None
    return f"won't stay loaded beside your other models (~{need:.0f} GB, {room:.0f} GB available)"


def planner_warning(name: str, hw: HardwareProfile, installed: set[str] | None = None, catalog: list[ModelEntry] | None = None) -> str | None:
    """Why `name` would be a slow planner here, or None. Unknown models get no warning."""
    catalog = catalog if catalog is not None else load_catalog()
    entry = _entry(name, catalog)
    if entry is None or context_limit(entry, hw) is None:
        return None  # unknown, or can't run here at all (model_fit says so)
    better = recommended_planner(hw, installed, catalog)
    b = _entry(better, catalog) if better and better != name else None
    notes = []
    tps = tokens_per_second(entry, hw)
    if tps < PLANNER_COMFORTABLE_TPS and b is not None and tokens_per_second(b, hw) >= tps * FASTER_BY:
        notes.append(f"slower here (~{tps:.0f} tokens/s; {better} ~{tokens_per_second(b, hw):.0f})")
    # Judged as if adopted: the roles it can take over move to it.
    memory = _memory_note([entry, *_writers(hw, None, catalog, entry).values()], hw)
    if memory:
        notes.append(memory)
    return _sentence(notes) if notes else None


def writer_warning(modality: str, name: str, hw: HardwareProfile, installed: set[str] | None = None,
                   planner_model: str = "", catalog: list[ModelEntry] | None = None) -> str | None:
    """Why `name` would make the `modality` role slow here, or None."""
    catalog = catalog if catalog is not None else load_catalog()
    entry = _entry(name, catalog)
    if entry is None or context_limit(entry, hw) is None:
        return None
    notes = []
    tps = tokens_per_second(entry, hw)
    fastest = max((tokens_per_second(e, hw) for e in candidates(modality, hw, catalog, installed) if e.runtime == "ollama"), default=0)
    if tps < WRITER_COMFORTABLE_TPS and fastest >= tps * FASTER_BY:
        notes.append(f"slower here (~{tps:.0f} tokens/s)")
    planner = _entry(planner_model.split("/", 1)[1], catalog) if planner_model.startswith(("ollama/", "ollama_chat/")) else None
    writers = _writers(hw, installed, catalog, planner, override=(modality, name))
    memory = _memory_note([*([planner] if planner else []), *writers.values()], hw)
    if memory:
        notes.append(memory)
    return _sentence(notes) if notes else None


def automatic_plan(hw: HardwareProfile, installed: set[str] | None, planner_model: str = "",
                   catalog: list[ModelEntry] | None = None) -> dict:
    """What Automatic uses for each writing role on this machine, and what it would download.

    The best balanced pick per role, counted together with a local planner, each role keeping a model
    made for it when the set fits in memory together (share_text_model); installed models win at equal
    quality, so a download happens only where it's better. The side panels, the wizard and the running task all read the
    same answer, so the screen says what will really run.

    Returns {"roles": {role: {"model", "installed", "disk_gb"}}, "downloads": [names], "download_gb"}."""
    catalog = catalog if catalog is not None else load_catalog()
    planner = None
    if planner_model.startswith(("ollama/", "ollama_chat/")):
        planner = _entry(planner_model.split("/", 1)[1], catalog)
    ideal: dict[str, ModelEntry | None] = {}
    for modality in TEXT_MODALITIES:
        try:
            ideal[modality] = best_match(modality, hw, catalog)
        except NoFittingModelError:
            ideal[modality] = None
    coder = ideal.get("coding")
    if coder is not None and installed is not None and coder.name not in installed:
        # an installed coder at least as good saves the download
        same_or_better = [c for c in candidates("coding", hw, catalog, installed)
                          if c.name in installed and c.runtime == "ollama" and c.quality_tier >= coder.quality_tier]
        if same_or_better:
            ideal["coding"] = max(same_or_better, key=lambda c: (c.quality_tier, tokens_per_second(c, hw)))
    # Each role its own model where the set fits in memory together, installed ones preferred at equal
    # quality, downloads where they're better (share_text_model's search).
    shared = share_text_model(ideal, hw, installed, planner=planner, share_installed=True, downloads_ok=True,
                              catalog=catalog) if ideal.get("coding") else ideal
    roles: dict[str, dict] = {}
    for modality in TEXT_MODALITIES:
        entry = shared.get(modality)
        if entry is None:
            continue
        roles[modality] = {"model": entry.name, "installed": installed is not None and entry.name in installed,
                           "disk_gb": entry.disk_gb}
    downloads = sorted({r["model"] for r in roles.values() if not r["installed"]})
    size = {r["model"]: r["disk_gb"] for r in roles.values()}
    return {"roles": roles, "downloads": downloads, "download_gb": round(sum(size[d] for d in downloads), 1)}
