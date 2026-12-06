import { useEffect, useState } from "react";
import type { InstalledModel } from "./state";

type Info = { ok: boolean; message: string; models: InstalledModel[] } | null;
type Result = { model: string; ok: boolean; message: string; n: number } | null;

// The models on disk, what each one is used for, and a way to remove one to free space.
// Removal is asked about in place; a model the planner, the Decision row or a role you chose
// depends on can't be removed until that choice changes (the reason is shown instead of the button).
export function InstalledModels({ info, result, busy, onRefresh, onRemove }: {
  info: Info; result: Result; busy: boolean; onRefresh: () => void; onRemove: (name: string) => void;
}) {
  const [confirm, setConfirm] = useState<string | null>(null);
  const [removing, setRemoving] = useState<string | null>(null);
  useEffect(() => { onRefresh(); /* eslint-disable-next-line */ }, []);
  useEffect(() => { setRemoving(null); setConfirm(null); }, [result?.n]);
  const models = info?.models ?? [];
  const total = models.reduce((sum, m) => sum + m.sizeGb, 0);
  return (
    <div className="mt-4 rounded-sm border border-mx-dim bg-mx-panel2 p-3" data-testid="installed-models">
      <div className="flex items-baseline">
        <span className="text-[11px] uppercase tracking-wide text-mx-mid">Installed models</span>
        {models.length > 0 && <span className="ml-2 text-[11px] text-mx-muted">{models.length} · ~{total.toFixed(1)} GB</span>}
        <button type="button" className="ml-auto text-[11px] text-mx-muted underline hover:text-mx-bright" onClick={onRefresh}>Refresh</button>
      </div>
      {!info && <p className="mt-1 text-xs italic text-mx-muted">Checking…</p>}
      {info && !info.ok && <p className="mt-1 text-xs text-mx-amber">{info.message}</p>}
      {info?.ok && models.length === 0 && <p className="mt-1 text-xs italic text-mx-muted">No local models are installed.</p>}
      <ul className="mt-2 space-y-1.5 text-xs">
        {models.map(m => (
          <li key={m.name} className="rounded-sm border border-mx-dim bg-mx-bg px-2 py-1.5" data-testid={`installed-${m.name}`}>
            <div className="flex items-center gap-2">
              <span className="min-w-0 flex-1 truncate font-medium text-mx-bright" title={m.name}>{m.name}</span>
              <span className="shrink-0 text-mx-muted">{m.sizeGb.toFixed(1)} GB</span>
              {!m.blocked && confirm !== m.name && (
                <button type="button" disabled={busy || removing !== null} onClick={() => setConfirm(m.name)} data-testid="remove-model"
                  title={busy ? "Wait for the running task to finish" : "Remove this model from disk"}
                  className="shrink-0 rounded-sm border border-mx-red px-2 py-0.5 text-mx-red hover:text-mx-bright disabled:opacity-40">
                  {removing === m.name ? "Removing…" : "Remove"}
                </button>
              )}
            </div>
            <div className="mt-0.5 text-[11px] text-mx-muted">
              {m.uses.length ? `Used for ${m.uses.join(", ")}` : "Not used by this project"}{m.managed ? "" : " · you installed it"}
            </div>
            {m.blocked && <div className="mt-0.5 text-[11px] text-mx-amber">{m.blocked}</div>}
            {confirm === m.name && (
              <div className="mt-1.5 flex flex-wrap items-center gap-2 text-[11px]" data-testid="remove-confirm">
                <span className="text-mx-red">
                  Remove {m.name} and free ~{m.sizeGb.toFixed(1)} GB?{m.uses.length ? " Its automatic role will use another installed model." : ""}
                </span>
                <button type="button" onClick={() => { setRemoving(m.name); setConfirm(null); onRemove(m.name); }} data-testid="remove-yes"
                  className="rounded-sm border border-mx-red px-2 py-0.5 text-mx-red hover:text-mx-bright">Remove</button>
                <button type="button" onClick={() => setConfirm(null)} className="rounded-sm border border-mx-dim px-2 py-0.5 text-mx-mid hover:text-mx-bright">Keep</button>
              </div>
            )}
          </li>
        ))}
      </ul>
      {result && <p className={"mt-2 text-xs " + (result.ok ? "text-mx-green" : "text-mx-red")} data-testid="remove-result">{result.message}</p>}
    </div>
  );
}
