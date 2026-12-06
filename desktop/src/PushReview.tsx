import { useEffect, useState } from "react";

export type PushProposal = {
  id: number; automatic: boolean; branch: string; remote: string; protected: boolean;
  files: string[]; file_count: number; unpushed: string[]; new_branch: boolean; message: string;
};

// The one place a push is approved: exactly what goes where, an editable message, and for main/master
// a warning plus a second, explicit tick. Nothing is committed or sent until "Push" is pressed.
export function PushReview({ proposal, onConfirm, onCancel }: {
  proposal: PushProposal; onConfirm: (message: string, confirmMain: boolean) => void; onCancel: () => void;
}) {
  const [message, setMessage] = useState(proposal.message);
  const [mainOk, setMainOk] = useState(false);
  useEffect(() => { setMessage(proposal.message); setMainOk(false); }, [proposal.id]);
  const files = proposal.files;
  const canPush = !!message.trim() && (!proposal.protected || mainOk);
  return (
    <div className="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-black/75 p-6" data-testid="push-review">
      <div role="dialog" aria-label="Review before pushing" className={"w-full max-w-lg rounded-sm border bg-mx-bg p-4 text-sm " + (proposal.protected ? "border-mx-red" : "border-mx-mid")}>
        <h2 className="text-base font-semibold uppercase tracking-widest text-mx-bright">Review before pushing</h2>
        {proposal.automatic && <p className="mt-1 text-xs text-mx-muted">The task you just ran changed files. Upload them?</p>}
        {proposal.protected && (
          <div className="mt-2 rounded-sm border border-mx-red bg-mx-panel2 p-2 text-mx-red" data-testid="push-main-warning">
            <div className="font-semibold">⚠ You're about to push to <code>{proposal.branch}</code></div>
            <div className="mt-0.5 text-xs text-mx-mid">This changes the main branch on GitHub directly: anyone using it, and anything that deploys from it, gets these changes. Usually you'd push a separate branch and merge it with a pull request.</div>
          </div>
        )}
        <dl className="mt-3 grid grid-cols-[auto,1fr] gap-x-3 gap-y-1 text-xs">
          <dt className="text-mx-muted">Branch</dt><dd className={proposal.protected ? "font-semibold text-mx-red" : "text-mx-bright"}>{proposal.branch}{proposal.new_branch ? " (new on GitHub)" : ""}</dd>
          <dt className="text-mx-muted">To</dt><dd className="break-all text-mx-mid">{proposal.remote}</dd>
          <dt className="text-mx-muted">Files</dt><dd className="text-mx-mid">{proposal.file_count ? `${proposal.file_count} changed, all of them will be committed` : "none (only commits already made)"}</dd>
        </dl>
        {files.length > 0 && (
          <ul className="mt-2 max-h-40 overflow-auto rounded-sm border border-mx-dim bg-mx-panel2 p-2 font-mono text-[11px] text-mx-mid" data-testid="push-files">
            {files.map(f => <li key={f}>{f}</li>)}
            {proposal.file_count > files.length && <li className="text-mx-muted">…and {proposal.file_count - files.length} more</li>}
          </ul>
        )}
        {proposal.unpushed.length > 0 && (
          <div className="mt-2 text-xs"><div className="text-mx-muted">Commits that will also go up:</div>
            <ul className="font-mono text-[11px] text-mx-mid">{proposal.unpushed.map(c => <li key={c}>{c}</li>)}</ul>
          </div>
        )}
        {proposal.file_count > 0 && (
          <label className="mt-3 block text-xs text-mx-muted">Commit message
            <input value={message} onChange={e => setMessage(e.target.value)} data-testid="push-message"
              className="mt-1 w-full rounded-sm border border-mx-dim bg-mx-panel2 px-2 py-1 text-sm text-mx-bright" />
          </label>
        )}
        {proposal.protected && (
          <label className="mt-3 flex items-start gap-2 text-xs text-mx-red">
            <input type="checkbox" checked={mainOk} onChange={e => setMainOk(e.target.checked)} data-testid="push-confirm-main" className="mt-0.5" />
            I understand this pushes straight to {proposal.branch}.
          </label>
        )}
        <div className="mt-4 flex gap-2">
          <button type="button" data-testid="push-confirm" disabled={!canPush} onClick={() => onConfirm(message, mainOk)}
            className={"rounded-sm border px-3 py-1 disabled:opacity-40 " + (proposal.protected ? "border-mx-red text-mx-red" : "border-mx-green text-mx-green hover:text-mx-bright")}>
            {proposal.protected ? `Push to ${proposal.branch}` : "Commit & push"}
          </button>
          <button type="button" data-testid="push-cancel" onClick={onCancel} className="rounded-sm border border-mx-dim px-3 py-1 text-mx-mid hover:text-mx-bright">Cancel, push nothing</button>
        </div>
      </div>
    </div>
  );
}
