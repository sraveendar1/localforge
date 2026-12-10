import { useEffect, useState } from "react";

export type PushProposal = {
  id: number; automatic: boolean; branch: string; remote: string; protected: boolean;
  files: string[]; file_count: number; unpushed: string[]; new_branch: boolean; message: string;
  identity?: { name: string; email: string; placeholder: boolean; use: { name: string; email: string } | null } | null;
};

const repoName = (remote: string) => remote.replace(/^https?:\/\/(www\.)?github\.com\//, "").replace(/\.git$/, "") || remote;

// The push confirmation, as a small card in the chat (above the message box, like an approval).
// Nothing is committed or sent until "Push" is pressed; main/master also needs the tick.
export function PushReview({ proposal, onConfirm, onCancel }: {
  proposal: PushProposal; onConfirm: (message: string, confirmMain: boolean) => void; onCancel: () => void;
}) {
  const [message, setMessage] = useState(proposal.message);
  const [mainOk, setMainOk] = useState(false);
  const [showFiles, setShowFiles] = useState(false);
  useEffect(() => { setMessage(proposal.message); setMainOk(false); setShowFiles(false); }, [proposal.id]);
  const canPush = (!proposal.file_count || !!message.trim()) && (!proposal.protected || mainOk);
  const what = [
    proposal.file_count ? `${proposal.file_count} file${proposal.file_count === 1 ? "" : "s"}` : "",
    proposal.unpushed.length ? `${proposal.unpushed.length} commit${proposal.unpushed.length === 1 ? "" : "s"}` : "",
  ].filter(Boolean).join(" + ");
  return (
    <div role="alertdialog" aria-label="Confirm push" data-testid="push-review"
      className={"m-3 rounded-sm border bg-mx-panel2 p-3 text-sm " + (proposal.protected ? "border-mx-red" : "border-mx-amber")}>
      <div className="flex flex-wrap items-baseline gap-x-2">
        <span className={"font-semibold " + (proposal.protected ? "text-mx-red" : "text-mx-amber")}>
          {proposal.protected ? "⚠ " : ""}Push {what} to <code>{proposal.branch}</code>{proposal.new_branch ? " (new)" : ""}
        </span>
        <span className="text-xs text-mx-muted">→ {repoName(proposal.remote)}</span>
        {(proposal.files.length > 0 || proposal.unpushed.length > 0) && (
          <button type="button" className="text-xs text-mx-muted underline hover:text-mx-bright" onClick={() => setShowFiles(v => !v)} data-testid="push-show-files">
            {showFiles ? "hide" : "show"} what
          </button>
        )}
      </div>
      {proposal.identity && (
        proposal.identity.use ? (
          <div className="mt-1 text-xs text-mx-amber" data-testid="push-identity">
            Your git settings sign commits as “{proposal.identity.name || "nobody"} &lt;{proposal.identity.email || "no email"}&gt;”, which looks like a placeholder,
            so this commit is signed as your GitHub account, <b>{proposal.identity.use.name}</b>. To fix it for good, run in Terminal:
            <code className="ml-1 select-all">git config --global user.name "Your Name"; git config --global user.email you@example-domain</code>
          </div>
        ) : (
          <div className="mt-1 text-xs text-mx-muted" data-testid="push-identity">
            Commits as {proposal.identity.name} &lt;{proposal.identity.email}&gt;{proposal.identity.placeholder ? " (looks like a placeholder: connect GitHub to sign as your account)" : ""}
          </div>
        )
      )}
      {proposal.protected && (
        <div className="mt-1 text-xs text-mx-red" data-testid="push-main-warning">This updates {proposal.branch} on GitHub directly. Usually you'd push a branch and merge it with a pull request.</div>
      )}
      {showFiles && (
        <ul className="mt-1.5 max-h-32 overflow-auto font-mono text-[11px] text-mx-mid" data-testid="push-files">
          {proposal.files.map(f => <li key={f}>{f}</li>)}
          {proposal.file_count > proposal.files.length && <li className="text-mx-muted">…and {proposal.file_count - proposal.files.length} more</li>}
          {proposal.unpushed.map(c => <li key={c} className="text-mx-muted">commit {c}</li>)}
        </ul>
      )}
      <div className="mt-2 flex flex-wrap items-center gap-2">
        {proposal.file_count > 0 && (
          <input value={message} onChange={e => setMessage(e.target.value)} data-testid="push-message" aria-label="Commit message" placeholder="Commit message"
            className="min-w-0 flex-1 rounded-sm border border-mx-dim bg-mx-bg px-2 py-1 text-sm text-mx-bright" />
        )}
        {proposal.protected && (
          <label className="flex items-center gap-1 text-xs text-mx-red">
            <input type="checkbox" checked={mainOk} onChange={e => setMainOk(e.target.checked)} data-testid="push-confirm-main" />
            push to {proposal.branch}
          </label>
        )}
        <button type="button" data-testid="push-confirm" disabled={!canPush} onClick={() => onConfirm(message, mainOk)}
          className={"rounded-sm border px-3 py-1 disabled:opacity-40 " + (proposal.protected ? "border-mx-red text-mx-red" : "border-mx-green text-mx-green hover:text-mx-bright")}>
          Push
        </button>
        <button type="button" data-testid="push-cancel" onClick={onCancel} className="rounded-sm border border-mx-dim px-3 py-1 text-mx-mid hover:text-mx-bright">Cancel</button>
      </div>
    </div>
  );
}
