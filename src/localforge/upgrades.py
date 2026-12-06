"""Keeping installed local models current (asked for: "when localforge
already has open-weight models installed, it doesn't check if there's a
better one ... replace it, like an upgrade, and remove the older ones to
free space").

Installed models win over better ones at run time on purpose -- a task
should never stop for a surprise multi-GB download. So upgrading is its own
step: `plan()` compares what's on disk with the balanced pick for this
machine (catalog.recommendations, which already weighs memory, speed and
free disk), and an upgrade is a model that is a strictly higher tier and
fits. The new model is downloaded first; the old one is removed only after
that, only when nothing uses it any more, and only if localforge installed
it (managed_models.json). A model the user pulled themselves is never
removed without them saying so in /upgrade.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from localforge import config
from localforge.catalog import ModelEntry, load_catalog, recommendations
from localforge.hardware import HardwareProfile

TEXT_MODALITIES = ("coding", "docs", "general")
# Free disk kept after a download, so an upgrade never fills the disk.
DISK_MARGIN_GB = 3.0
# How the user wants upgrades handled: "always" (in the background, with a
# one-line note), "never", or unset (ask the first time one is found).
AUTO_UPGRADE_ENV_VAR = "LOCALFORGE_AUTO_UPGRADE"


def _managed_file():
    return config.CONFIG_DIR / "managed_models.json"


# --- which models localforge installed ------------------------------------------


def managed() -> set[str]:
    try:
        data = json.loads(_managed_file().read_text())
        return {str(name) for name in data} if isinstance(data, list) else set()
    except (OSError, ValueError):
        return set()


def _save(names: set[str]) -> None:
    path = _managed_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sorted(names), indent=1) + "\n")


def mark_managed(name: str) -> None:
    """Record that localforge downloaded `name` (so it may remove it later)."""
    names = managed()
    if name not in names:
        _save(names | {name})


def unmark(name: str) -> None:
    names = managed()
    if name in names:
        _save(names - {name})


# --- the plan -------------------------------------------------------------------


@dataclass
class Upgrade:
    old: str
    new: ModelEntry
    modalities: list[str]
    why: str = ""  # in plain words: what gets better (shown beside the suggestion)


@dataclass
class Plan:
    upgrades: list[Upgrade] = field(default_factory=list)
    remove: list[str] = field(default_factory=list)  # installed by localforge, no longer used
    unused_own: list[str] = field(default_factory=list)  # the user's own, no longer used: only mentioned
    download_gb: float = 0.0
    freed_gb: float = 0.0
    blocked: str | None = None  # why the upgrades can't happen now (disk space)
    skipped: list[str] = field(default_factory=list)  # roles the user pinned: never upgraded

    @property
    def empty(self) -> bool:
        return not self.upgrades and not self.remove

    def summary(self) -> list[str]:
        lines = [f"{', '.join(u.modalities)}: {u.old} -> {u.new.name} (~{u.new.disk_gb:g} GB){f' -- {u.why}' if u.why else ''}" for u in self.upgrades]
        lines += [f"then remove {name} (LocalForge installed it; nothing uses it afterwards)" for name in self.remove]
        return lines


def _why(old: ModelEntry | None, new: ModelEntry, hw: HardwareProfile, misfit: bool) -> str:
    from localforge.catalog import context_limit, tokens_per_second

    speed = tokens_per_second(new, hw)
    window = context_limit(new, hw) or 0
    here = f"~{speed:.0f} tokens/s and a {window // 1024}k context window on this machine"
    if misfit or old is None:
        return f"the current model doesn't fit this machine's memory; this one does ({here})"
    return f"quality tier {old.quality_tier} -> {new.quality_tier}, {here}"


def plan(
    hw: HardwareProfile,
    installed: dict[str, int],
    catalog: list[ModelEntry] | None = None,
    keep: set[str] | frozenset[str] = frozenset(),
    managed_names: set[str] | None = None,
    pinned: dict[str, str | None] | None = None,
) -> Plan:
    """What upgrading would do here. `installed` maps Ollama tags on disk to
    their size in bytes; `keep` names models that must stay (the local
    orchestrator, a pinned Decision model); `managed_names` defaults to what
    localforge installed; `pinned` maps a role the user chose a model for
    ("coding": "qwen2.5-coder:7b", or None for a paid/cloud model) -- those
    roles are never upgraded and their model is never removed.

    The plan is checked by simulation: it only suggests a download that the
    app would really pick afterwards (installed models win at run time, so a
    "better" model that loses to something already installed would be a
    wasted download), and only removes what nothing would use afterwards."""
    catalog = catalog if catalog is not None else load_catalog()
    managed_names = managed() if managed_names is None else managed_names
    pinned = pinned or {}
    by_name = {e.name: e for e in catalog}
    on_disk = set(installed)
    auto = [m for m in TEXT_MODALITIES if m not in pinned]
    current = recommendations(hw, catalog, installed=on_disk)
    ideal = recommendations(hw, catalog)  # ignoring what's installed: what we'd pick fresh

    result = Plan(skipped=[m for m in TEXT_MODALITIES if m in pinned])
    # 1. candidates: a role whose fresh pick is strictly better, or whose installed model no longer fits
    candidates: dict[str, tuple[str, bool]] = {}  # new model -> (old, misfit)
    for modality in auto:
        cur, best = current.get(modality), ideal.get(modality)
        if cur is None or best is None:
            continue
        old, misfit = cur.name, False
        if cur.name not in on_disk:
            misfits = [e.name for e in catalog if e.modality == modality and e.name in on_disk]
            if not misfits:
                continue  # nothing installed for this role: setup's job, not an upgrade
            old, misfit, best = misfits[0], True, cur
        if best.name in on_disk or best.name == old:
            continue
        if misfit or best.quality_tier > cur.quality_tier:
            candidates.setdefault(best.name, (old, misfit))

    # 2. simulate: keep only downloads the app would really use afterwards; repeat until stable
    while True:
        after = on_disk | set(candidates)
        picks = recommendations(hw, catalog, installed=after)
        used_by = {name: [m for m in auto if picks.get(m) is not None and picks[m].name == name] for name in candidates}
        unused = [name for name, roles in used_by.items() if not roles]
        if not unused:
            break
        for name in unused:
            candidates.pop(name)

    for name, (old, misfit) in candidates.items():
        roles = used_by[name]
        olds = sorted({current[m].name for m in roles if current.get(m) is not None and current[m].name in on_disk} or {old})
        old_entry = by_name.get(olds[0])
        result.upgrades.append(Upgrade(old=", ".join(olds), new=by_name[name], modalities=roles, why=_why(old_entry, by_name[name], hw, misfit)))

    result.download_gb = sum(u.new.disk_gb for u in result.upgrades)
    if result.upgrades and hw.free_disk_gb < result.download_gb + DISK_MARGIN_GB:
        result.blocked = (
            f"needs {result.download_gb:g} GB free (plus {DISK_MARGIN_GB:g} GB to spare) and this disk has "
            f"{hw.free_disk_gb:g} GB"
        )
        result.upgrades, result.download_gb = [], 0.0
        picks = current

    final = {picks[m].name for m in auto if picks.get(m) is not None}
    used = final | set(keep) | {name for name in pinned.values() if name}
    catalog_names = {e.name for e in catalog if e.runtime == "ollama"}
    for name in sorted(on_disk & catalog_names - used):
        (result.remove if name in managed_names else result.unused_own).append(name)
    result.freed_gb = round(sum(installed.get(n, 0) for n in result.remove) / 1e9, 1)
    return result


def pinned_roles() -> dict[str, str | None]:
    """Roles the user chose a model for (this project's models file or the defaults): a local tag, or
    None for a paid/cloud model. Upgrades leave these roles, and their models, alone."""
    from localforge import delegate_target

    out: dict[str, str | None] = {}
    for modality in TEXT_MODALITIES:
        target = delegate_target.get(modality)
        if target.kind != "auto":
            out[modality] = target.model if target.kind == "ollama" else None
    return out


def local_orchestrator() -> set[str]:
    """Models that must stay whatever an upgrade does: the saved local orchestrator's Ollama tag, and a
    pinned Decision model."""
    import os

    keep: set[str] = set()
    decision = (os.environ.get(config.DECISION_MODEL_ENV_VAR) or "").strip()
    if decision and decision != "auto":
        keep.add(decision)
    model = os.environ.get(config.FRONTIER_MODEL_ENV_VAR) or ""
    for prefix in ("ollama/", "ollama_chat/"):
        if model.startswith(prefix):
            keep.add(model[len(prefix) :])
    return keep
