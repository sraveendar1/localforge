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

// Online research runs by itself when the dialog opens and the catalog has nothing better, at most once
// a day (it uses the planning model, so it isn't free and can be slow with a local planner).
const RESEARCH_KEY = "localforge.lastAutoResearch";
const RESEARCH_EVERY_MS = 24 * 60 * 60 * 1000;
function researchedRecently(): boolean {
  try { return Date.now() - Number(localStorage.getItem(RESEARCH_KEY) || 0) < RESEARCH_EVERY_MS; } catch { return false; }
}
function markResearched(): void {
  try { localStorage.setItem(RESEARCH_KEY, String(Date.now())); } catch { /* not remembered: it may run again next time */ }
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
  const [autoWaiting, setAutoWaiting] = useState(false);  // research is waiting for the running task to finish
  const research = upgrade?.research;
  const plan = upgrade?.plan;
  // The catalog found nothing better: look online by itself, once a day, after any running task.
  useEffect(() => {
    if (!connected || !plan || !plan.ok || !plan.empty || research?.running || research?.suggestions?.length || research?.ok !== null && research?.ok !== undefined) return;
    if (researchedRecently()) return;
    if (taskRunning) { setAutoWaiting(true); return; }
    setAutoWaiting(false);
    markResearched();
    onUpgrade("research");
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [connected, plan, taskRunning, research?.running]);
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
        {autoWaiting && !research?.running && (
          <p className="mb-2 text-[11px] text-mx-amber" data-testid="research-waiting">LocalForge's list has nothing better. It will look online for newer models as soon as the current task finishes (your planning model does the searching).</p>
        )}
        {research?.running && (
          <p className="mb-2 text-[11px] text-mx-muted" data-testid="research-auto-note">Looking online for newer models… Your planning model does the searching, so with a free local planner this can take a few minutes. You can close this; the results will be here when you come back.</p>
        )}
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
