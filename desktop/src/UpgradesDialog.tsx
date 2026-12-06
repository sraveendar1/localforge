import { useEffect, useState } from "react";
import { UpgradeCard } from "./ModelsPanel";
import { InstalledModels } from "./InstalledModels";
import type { InstalledModel, PullState, UpgradeState } from "./state";

type Action = "check" | "apply" | "research" | "adopt";

// Is a better local model available? True only once a check found one that can be installed.
export function upgradeAvailable(u?: UpgradeState): boolean {
  const p = u?.plan;
  return !!(p && p.ok && !p.empty && !p.blocked) || !!u?.research?.suggestions?.length;
}

// LLM upgrades, opened from File → LLM Upgrades…: the catalog check and live research for newer models.
export function UpgradesDialog({ upgrade, pulls, connected, onUpgrade, onClose, installed, deleteResult, taskRunning, onRefreshInstalled, onRemove }: {
  upgrade?: UpgradeState; pulls?: { [model: string]: PullState }; connected: boolean;
  installed: { ok: boolean; message: string; models: InstalledModel[] } | null;
  deleteResult: { model: string; ok: boolean; message: string; n: number } | null;
  taskRunning: boolean; onRefreshInstalled: () => void; onRemove: (name: string) => void;
  onUpgrade: (action: Action, extra?: { [key: string]: unknown }) => void; onClose: () => void;
}) {
  const [busy, setBusy] = useState<"" | "check" | "apply">("");
  useEffect(() => setBusy(""), [upgrade?.plan, upgrade?.result]);
  useEffect(() => { if (!upgrade?.plan) { setBusy("check"); onUpgrade("check"); } /* eslint-disable-next-line */ }, []);
  useEffect(() => {
    const key = (e: KeyboardEvent) => { if (e.key === "Escape") onClose(); };
    window.addEventListener("keydown", key);
    return () => window.removeEventListener("keydown", key);
  }, [onClose]);
  return (
    <div className="fixed inset-0 z-40 flex items-start justify-center overflow-y-auto bg-black/70 p-6" data-testid="upgrades-dialog">
      <div role="dialog" aria-label="LLM upgrades" className="w-full max-w-lg rounded-sm border border-mx-mid bg-mx-bg p-4 text-sm">
        <div className="flex items-center">
          <h2 className="text-base font-semibold uppercase tracking-widest text-mx-bright">LLM upgrades</h2>
          <button type="button" className="ml-auto text-mx-muted hover:text-mx-bright" onClick={onClose} aria-label="Close">✕</button>
        </div>
        <p className="mb-3 mt-1 text-mx-mid">Is there a better open-weight model for this machine? Check the catalog, research newer models online, or remove models you don't need.</p>
        <UpgradeCard
          upgrade={upgrade} pulls={pulls} busy={busy} connected={connected}
          onCheck={() => { setBusy("check"); onUpgrade("check"); }}
          onApply={() => { setBusy("apply"); onUpgrade("apply"); }}
          onResearch={() => onUpgrade("research")}
          onAdopt={(s, deleteOld) => onUpgrade("adopt", { model: s.name, modality: s.modality, replace: s.replaces, delete_old: deleteOld })}
        />
        <InstalledModels info={installed} result={deleteResult} busy={taskRunning} onRefresh={onRefreshInstalled} onRemove={onRemove} />
      </div>
    </div>
  );
}
