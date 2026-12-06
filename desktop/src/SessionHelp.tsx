import { useEffect } from "react";

type Step = { id: string; label: string; state: string; detail: string; fix: string };
type Check = { steps: Step[]; ok: boolean; model: string } | null;

const ICON: { [s: string]: string } = { ok: "✓", warn: "!", fail: "✗" };
const COLOR: { [s: string]: string } = { ok: "text-mx-green", warn: "text-mx-amber", fail: "text-mx-red" };

// A self-guided walk-through for getting the planner connected again: it checks each link on the route
// the app really uses, says what it found, and puts the fix for a broken one right beside it.
export function SessionHelp({ check, checking, signingIn, provider, onRun, onSignIn, onKeys, onSwitch, onClose }: {
  check: Check; checking: boolean; signingIn: boolean; provider: string;
  onRun: () => void; onSignIn: () => void; onKeys: () => void; onSwitch: () => void; onClose: () => void;
}) {
  useEffect(() => { onRun(); /* eslint-disable-next-line */ }, []);
  useEffect(() => {
    const key = (e: KeyboardEvent) => { if (e.key === "Escape") onClose(); };
    window.addEventListener("keydown", key);
    return () => window.removeEventListener("keydown", key);
  }, [onClose]);
  const steps = check?.steps ?? [];
  const failing = steps.find(s => s.state === "fail");
  return (
    <div className="fixed inset-0 z-40 flex items-center justify-center bg-black/70 p-4" data-testid="session-help">
      <div role="dialog" aria-label="Get connected again" className="max-h-full w-full max-w-lg overflow-auto rounded-sm border border-mx-mid bg-mx-bg p-4 text-sm">
        <div className="flex items-center">
          <h2 className="text-base font-semibold uppercase tracking-widest text-mx-bright">Get connected again</h2>
          <button type="button" className="ml-auto text-mx-muted hover:text-mx-bright" onClick={onClose} aria-label="Close">✕</button>
        </div>
        <p className="mt-1 text-mx-mid">I'll check each step between this window and {check?.model || "your planner model"}. Fix the first red one, then check again.</p>
        <ol className="mt-3 space-y-2">
          {checking && <li className="text-mx-muted" data-testid="session-checking">Checking… (this takes a few seconds)</li>}
          {!checking && steps.map((s, i) => (
            <li key={s.id} className="rounded-sm border border-mx-dim bg-mx-panel2 p-2" data-testid={`session-step-${s.id}`}>
              <div className={"font-semibold " + (COLOR[s.state] ?? "text-mx-mid")}>{ICON[s.state] ?? "•"} {i + 1}. {s.label}</div>
              {s.detail && <div className="mt-0.5 text-mx-mid">{s.detail}</div>}
              {s.state !== "ok" && s.fix === "signin" && (
                <button type="button" data-testid="session-signin" disabled={signingIn} onClick={onSignIn} className="mt-1.5 rounded-sm border border-mx-green px-2 py-1 text-mx-green hover:text-mx-bright disabled:opacity-60">
                  {signingIn ? "Waiting for the browser…" : `Sign in to ${provider ? provider.charAt(0).toUpperCase() + provider.slice(1) : "your account"}`}
                </button>
              )}
              {s.state !== "ok" && s.fix === "keys" && <button type="button" onClick={onKeys} className="mt-1.5 rounded-sm border border-mx-green px-2 py-1 text-mx-green hover:text-mx-bright">Add or replace the API key</button>}
              {s.state !== "ok" && s.fix === "switch" && <button type="button" onClick={onSwitch} className="mt-1.5 rounded-sm border border-mx-green px-2 py-1 text-mx-green hover:text-mx-bright">Choose another planner model</button>}
            </li>
          ))}
        </ol>
        {!checking && check && (
          <div className={"mt-3 rounded-sm border p-2 " + (check.ok ? "border-mx-green text-mx-green" : "border-mx-amber text-mx-amber")} data-testid="session-verdict">
            {check.ok ? "Everything on the route works. Close this and send your message again." : failing ? "Fix the red step above, then press “Check again”." : "No blocking problem found; see the notes above."}
          </div>
        )}
        <div className="mt-3 flex gap-2">
          <button type="button" data-testid="session-recheck" disabled={checking} onClick={onRun} className="rounded-sm border border-mx-mid px-3 py-1 text-mx-bright disabled:opacity-60">Check again</button>
          <button type="button" onClick={onSwitch} className="rounded-sm border border-mx-dim px-3 py-1 text-mx-mid hover:text-mx-bright">Use a different model instead</button>
          <button type="button" onClick={onClose} className="ml-auto rounded-sm border border-mx-dim px-3 py-1 text-mx-mid hover:text-mx-bright">Close</button>
        </div>
      </div>
    </div>
  );
}
