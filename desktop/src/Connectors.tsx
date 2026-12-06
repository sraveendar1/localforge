import { useEffect, useState } from "react";
import type { Connector, GitStatus } from "./state";
import { openLink } from "./RichText";

type Result = { id: string; ok: boolean; message: string; n: number } | null;

function statusLine(s?: GitStatus): string {
  if (!s) return "";
  if (!s.is_repo) return s.error || "Not a git repository yet";
  const parts = [`branch ${s.branch}`];
  if (s.changes) parts.push(`${s.changes} changed file${s.changes === 1 ? "" : "s"}`);
  if (s.ahead) parts.push(`${s.ahead} commit${s.ahead === 1 ? "" : "s"} not pushed`);
  if (!s.changes && !s.ahead) parts.push("up to date");
  return parts.join(" · ");
}

// Right panel: only the connectors switched on for this project folder.
export function ActiveConnectors({ items, onManage, onUpload, busy }: {
  items: Connector[]; onManage: () => void; onUpload: () => void; busy: boolean;
}) {
  const active = items.filter(c => c.enabled);
  return (
    <div data-testid="active-connectors" className="text-xs">
      {active.length === 0 ? (
        <p className="italic text-mx-muted">No connectors are on for this project.</p>
      ) : (
        <ul className="space-y-2">
          {active.map(c => (
            <li key={c.id} className="rounded-sm border border-mx-dim bg-mx-panel2 p-2">
              <div className="flex items-center gap-2">
                <span className="font-semibold text-mx-bright">{c.name}</span>
                <span className={c.connected ? "text-mx-green" : "text-mx-amber"}>{c.connected ? `● ${c.account || "connected"}` : "● not connected"}</span>
              </div>
              <div className="mt-0.5 text-mx-muted">{statusLine(c.status)}</div>
              {c.auto_upload && <div className="text-mx-muted">Asks to upload after each task</div>}
              {c.id === "github" && c.connected && c.status?.is_repo && (
                <button type="button" disabled={busy} onClick={onUpload} data-testid="connector-quick-upload"
                  className="mt-1.5 rounded-sm border border-mx-green px-2 py-0.5 text-mx-green hover:text-mx-bright disabled:opacity-50">Review &amp; push…</button>
              )}
            </li>
          ))}
        </ul>
      )}
      <button type="button" onClick={onManage} className="mt-2 text-mx-muted underline hover:text-mx-bright">Manage connectors…</button>
    </div>
  );
}

// The Connectors dialog (opened from the top bar): connect an account once, then choose per project.
export function ConnectorsDialog({ items, result, send, onClose, running }: {
  items: Connector[]; result: Result; send: (o: object) => void; onClose: () => void; running: boolean;
}) {
  const [token, setToken] = useState("");
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState("");
  useEffect(() => { send({ type: "connectors_request" }); /* eslint-disable-next-line */ }, []);
  useEffect(() => { setBusy(""); if (result?.ok) setToken(""); }, [result?.n]);
  useEffect(() => {
    const key = (e: KeyboardEvent) => { if (e.key === "Escape") onClose(); };
    window.addEventListener("keydown", key);
    return () => window.removeEventListener("keydown", key);
  }, [onClose]);
  const btn = "rounded-sm border px-2 py-1 disabled:opacity-50 ";
  return (
    <div className="fixed inset-0 z-40 flex items-start justify-center overflow-y-auto bg-black/70 p-6" data-testid="connectors-dialog">
      <div role="dialog" aria-label="Connectors" className="w-full max-w-lg rounded-sm border border-mx-mid bg-mx-bg p-4 text-sm">
        <div className="flex items-center">
          <h2 className="text-base font-semibold uppercase tracking-widest text-mx-bright">Connectors</h2>
          <button type="button" className="ml-auto text-mx-muted hover:text-mx-bright" onClick={onClose} aria-label="Close">✕</button>
        </div>
        <p className="mt-1 text-mx-mid">Connect an account once; switch it on only for the projects that should use it. Connectors are used by LocalForge only.</p>
        {items.map(c => (
          <section key={c.id} className="mt-3 rounded-sm border border-mx-dim bg-mx-panel2 p-3" data-testid={`connector-${c.id}`}>
            <div className="flex items-center gap-2">
              <span className="font-semibold text-mx-bright">{c.name}</span>
              <span className={"text-xs " + (c.connected ? "text-mx-green" : "text-mx-muted")}>{c.connected ? `connected as ${c.account || "you"}` : "not connected"}</span>
            </div>
            <p className="mt-0.5 text-xs text-mx-muted">{c.description}</p>

            {!c.connected ? (
              <div className="mt-2 space-y-1.5">
                <div className="text-xs text-mx-mid">1. <button type="button" className="text-mx-green underline" onClick={() => openLink(c.token_page)}>Create a token on GitHub</button> (tick <b>repo</b>), 2. paste it here:</div>
                <div className="flex gap-2">
                  <input type="password" value={token} onChange={e => setToken(e.target.value)} placeholder="ghp_… or github_pat_…" data-testid="github-token"
                    className="min-w-0 flex-1 rounded-sm border border-mx-dim bg-mx-bg px-2 py-1 text-mx-bright" />
                  <button type="button" disabled={!token.trim() || !!busy} data-testid="github-connect" className={btn + "border-mx-green text-mx-green hover:text-mx-bright"}
                    onClick={() => { setBusy("connect"); send({ type: "connector_connect", id: c.id, token }); }}>{busy === "connect" ? "Checking…" : "Connect"}</button>
                </div>
              </div>
            ) : (
              <div className="mt-2 space-y-2">
                <label className="flex items-center gap-2 text-mx-mid">
                  <input type="checkbox" checked={c.enabled} data-testid="connector-enabled" onChange={e => send({ type: "connector_set", id: c.id, enabled: e.target.checked })} />
                  Use in this project
                </label>
                {c.enabled && (
                  <>
                    <label className="flex items-center gap-2 text-mx-mid">
                      <input type="checkbox" checked={c.auto_upload} data-testid="connector-auto" onChange={e => send({ type: "connector_set", id: c.id, enabled: true, auto_upload: e.target.checked })} />
                      Offer to upload after each finished task
                    </label>
                    <p className="-mt-1 pl-6 text-[11px] text-mx-muted">When a task changes files, you're shown what would be pushed and asked first. Nothing is ever pushed without your OK; pushing to main or master asks twice.</p>
                    <div className="text-xs text-mx-muted">{statusLine(c.status)}{c.status?.remote ? ` · ${c.status.remote}` : ""}</div>
                    {c.status?.is_repo && (
                      <div className="flex gap-2">
                        <input value={message} onChange={e => setMessage(e.target.value)} placeholder="Commit message" data-testid="commit-message"
                          className="min-w-0 flex-1 rounded-sm border border-mx-dim bg-mx-bg px-2 py-1 text-mx-bright" />
                        <button type="button" disabled={!!busy || running} data-testid="github-upload" title={running ? "Wait for the running task to finish" : ""}
                          className={btn + "border-mx-green text-mx-green hover:text-mx-bright"}
                          onClick={() => { setBusy("upload"); send({ type: "connector_upload", id: c.id, message }); }}>{busy === "upload" ? "Preparing…" : "Review & push…"}</button>
                      </div>
                    )}
                  </>
                )}
                <button type="button" className="text-xs text-mx-muted underline hover:text-mx-red" onClick={() => send({ type: "connector_disconnect", id: c.id })}>Disconnect GitHub</button>
              </div>
            )}
            {result && result.id === c.id && (
              <div className={"mt-2 text-xs " + (result.ok ? "text-mx-green" : "text-mx-red")} data-testid="connector-result">{result.message}</div>
            )}
          </section>
        ))}
        <p className="mt-3 text-[11px] text-mx-muted">More connectors will be added here.</p>
      </div>
    </div>
  );
}
