import { useEffect, useState } from "react";
import { ThisComputerCard } from "./ThisComputer";
import type { Connector, DesktopStatus, GitStatus, GithubRepo } from "./state";
import { openLink } from "./RichText";

type Result = { id: string; ok: boolean; message: string; n: number } | null;

function statusLine(s?: GitStatus): string {
  if (!s) return "";
  if (!s.is_repo) return s.error || "Not a git repository yet";
  const parts = [`branch ${s.branch}`];
  if (s.changes) parts.push(`${s.changes} changed file${s.changes === 1 ? "" : "s"}`);
  if (s.ahead) parts.push(`${s.ahead} commit${s.ahead === 1 ? "" : "s"} not pushed`);
  if (s.behind) parts.push(`${s.behind} new on GitHub`);
  if (!s.changes && !s.ahead && !s.behind) parts.push("up to date");
  return parts.join(" · ");
}

// Right panel: only the connectors switched on for this project folder.
export function ActiveConnectors({ items, onManage, onUpload, onPull, busy }: {
  items: Connector[]; onManage: () => void; onUpload: () => void; onPull?: () => void; busy: boolean;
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
                <div className="mt-1.5 flex gap-2">
                  <button type="button" disabled={busy} onClick={onUpload} data-testid="connector-quick-upload"
                    className="rounded-sm border border-mx-green px-2 py-0.5 text-mx-green hover:text-mx-bright disabled:opacity-50">Review &amp; push…</button>
                  {onPull && c.status?.remote && (
                    <button type="button" disabled={busy} onClick={onPull} data-testid="connector-quick-pull"
                      className="rounded-sm border border-mx-mid px-2 py-0.5 text-mx-mid hover:text-mx-bright disabled:opacity-50">Pull</button>
                  )}
                </div>
              )}
            </li>
          ))}
        </ul>
      )}
      <button type="button" onClick={onManage} className="mt-2 text-mx-muted underline hover:text-mx-bright">Manage connectors…</button>
    </div>
  );
}

// A new project has no GitHub repository yet: one click creates it, links the folder and shows the
// push card for the first commit.
function CreateRepo({ suggested, busy, disabled, onCreate }: {
  suggested: string; busy: boolean; disabled: boolean; onCreate: (name: string, isPrivate: boolean) => void;
}) {
  const [name, setName] = useState(suggested);
  const [isPrivate, setPrivate] = useState(true);
  const valid = /^[A-Za-z0-9._-]{1,100}$/.test(name.trim());
  return (
    <div className="rounded-sm border border-mx-amber bg-mx-bg p-2 text-xs" data-testid="create-repo">
      <div className="font-semibold text-mx-amber">This folder isn't on GitHub yet</div>
      <div className="mt-0.5 text-mx-muted">Create a repository for it on your account and push this project there.</div>
      <div className="mt-2 flex flex-wrap items-center gap-2">
        <input value={name} onChange={e => setName(e.target.value)} aria-label="Repository name" data-testid="repo-name"
          className="min-w-0 flex-1 rounded-sm border border-mx-dim bg-mx-panel2 px-2 py-1 text-sm text-mx-bright" />
        <div className="flex overflow-hidden rounded-sm border border-mx-dim" role="radiogroup" aria-label="Visibility">
          {[true, false].map(p => (
            <button key={String(p)} type="button" role="radio" aria-checked={isPrivate === p} onClick={() => setPrivate(p)} data-testid={p ? "repo-private" : "repo-public"}
              className={"px-2 py-1 " + (isPrivate === p ? "bg-mx-dim text-mx-bright" : "text-mx-muted hover:text-mx-bright")}>{p ? "Private" : "Public"}</button>
          ))}
        </div>
        <button type="button" disabled={!valid || busy || disabled} data-testid="create-repo-button" onClick={() => onCreate(name.trim(), isPrivate)}
          title={disabled ? "Wait for the running task to finish" : ""}
          className="rounded-sm border border-mx-green px-3 py-1 text-mx-green hover:text-mx-bright disabled:opacity-40">
          {busy ? "Creating…" : "Create & push…"}
        </button>
      </div>
      {!valid && name && <div className="mt-1 text-mx-red">Use only letters, numbers, dots, dashes and underscores.</div>}
      <div className="mt-1 text-[11px] text-mx-muted">Adds a .gitignore (keeps .env and secrets out) if there isn't one. You review the first push before anything is sent.</div>
    </div>
  );
}

// A folder that isn't on GitHub yet: link it to a repository that already exists there (yours, or one
// shared with you), which brings its files down; push and pull work from then on.
function LinkRepo({ repos, busy, disabled, send, onLink }: {
  repos: { ok: boolean; repos: GithubRepo[]; message: string } | null; busy: boolean; disabled: boolean;
  send: (o: object) => void; onLink: (repo: string) => void;
}) {
  const [query, setQuery] = useState("");
  useEffect(() => { send({ type: "github_repos_request" }); /* eslint-disable-next-line */ }, []);
  const q = query.trim().toLowerCase();
  const typed = /github\.com[:/]|^[\w.-]+\/[\w.-]+$/.test(query.trim());
  const shown = (repos?.repos ?? []).filter(r => !q || r.full_name.toLowerCase().includes(q.replace(/^https?:\/\/github\.com\//, ""))).slice(0, 8);
  return (
    <div className="rounded-sm border border-mx-dim bg-mx-bg p-2 text-xs" data-testid="link-repo">
      <div className="text-mx-muted">Pick one of your repositories, or paste its GitHub address. Its files come down into this folder; anything already here stays, as changes you can review and push.</div>
      <input value={query} onChange={e => setQuery(e.target.value)} placeholder="Search, or paste https://github.com/owner/name" data-testid="link-repo-input"
        className="mt-2 w-full rounded-sm border border-mx-dim bg-mx-panel2 px-2 py-1 text-sm text-mx-bright" />
      {repos === null && <div className="mt-1 text-mx-muted">Loading your repositories…</div>}
      {repos && !repos.ok && <div className="mt-1 text-mx-red">{repos.message}</div>}
      <ul className="mt-1 max-h-48 overflow-y-auto">
        {shown.map(r => (
          <li key={r.full_name} className="flex items-center gap-2 py-0.5">
            <span className="min-w-0 flex-1 truncate text-mx-mid" title={r.description}>{r.full_name} <span className="text-mx-muted">· {r.private ? "private" : "public"} · {r.default_branch}</span></span>
            <button type="button" disabled={busy || disabled} onClick={() => onLink(r.full_name)} data-testid={`link-${r.full_name}`}
              className="shrink-0 rounded-sm border border-mx-green px-2 py-0.5 text-mx-green hover:text-mx-bright disabled:opacity-40">Link</button>
          </li>
        ))}
      </ul>
      {typed && !shown.some(r => query.includes(r.full_name)) && (
        <button type="button" disabled={busy || disabled} onClick={() => onLink(query.trim())} data-testid="link-typed"
          className="mt-1 rounded-sm border border-mx-green px-2 py-0.5 text-mx-green hover:text-mx-bright disabled:opacity-40">{busy ? "Linking…" : `Link ${query.trim()}`}</button>
      )}
    </div>
  );
}

// The Connectors dialog (opened from the top bar): connect an account once, then choose per project.
export function ConnectorsDialog({ items, result, send, onClose, running, repos, desktop }: {
  desktop?: DesktopStatus | null;
  items: Connector[]; result: (Result & { needsMerge?: boolean; branchOffer?: string; branchStarted?: boolean }) | null; send: (o: object) => void; onClose: () => void; running: boolean;
  repos?: { ok: boolean; repos: GithubRepo[]; message: string } | null;
}) {
  const [linkMode, setLinkMode] = useState<"new" | "existing">("existing");
  const [tokens, setTokens] = useState<Record<string, string>>({});
  const [urls, setUrls] = useState<Record<string, string>>({});
  const [branch, setBranch] = useState("");
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState("");
  useEffect(() => { send({ type: "connectors_request" }); send({ type: "desktop_status_request" }); /* eslint-disable-next-line */ }, []);
  useEffect(() => { setBusy(""); if (result?.ok) setTokens({}); if (result?.branchOffer) setBranch(result.branchOffer); }, [result?.n]);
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
        <p className="mt-1 text-mx-mid">Connect an account once; switch it on only for the projects that should use it. Connectors are used by Wednesday only.</p>
        <ThisComputerCard status={desktop ?? null} send={send} />
        {items.map(c => (
          <section key={c.id} className="mt-3 rounded-sm border border-mx-dim bg-mx-panel2 p-3" data-testid={`connector-${c.id}`}>
            <div className="flex items-center gap-2">
              <span className="font-semibold text-mx-bright">{c.name}</span>
              <span className={"text-xs " + (c.connected ? "text-mx-green" : "text-mx-muted")}>{c.connected ? `connected as ${c.account || "you"}` : "not connected"}</span>
            </div>
            <p className="mt-0.5 text-xs text-mx-muted">{c.description}</p>

            {!c.connected ? (
              <div className="mt-2 space-y-1.5">
                {c.id === "github" ? (
                  <div className="text-xs text-mx-mid">1. <button type="button" className="text-mx-green underline" onClick={() => c.token_page && openLink(c.token_page)}>Create a token on GitHub</button> (tick <b>repo</b>), 2. paste it here:</div>
                ) : (
                  <div className="text-xs text-mx-mid">{c.token_page && <><button type="button" className="text-mx-green underline" onClick={() => openLink(c.token_page!)}>Get the credentials</button>, then paste </>}{c.token_hint}</div>
                )}
                {c.needs_url && (
                  <input value={urls[c.id] ?? ""} onChange={e => setUrls({ ...urls, [c.id]: e.target.value })} placeholder="https://your-site.com" data-testid={`${c.id}-url`}
                    className="w-full rounded-sm border border-mx-dim bg-mx-bg px-2 py-1 text-mx-bright" />
                )}
                <div className="flex gap-2">
                  <input type="password" value={tokens[c.id] ?? ""} onChange={e => setTokens({ ...tokens, [c.id]: e.target.value })}
                    placeholder={c.id === "github" ? "ghp_… or github_pat_…" : (c.token_hint ?? "token").split(" (")[0]} data-testid={`${c.id}-token`}
                    className="min-w-0 flex-1 rounded-sm border border-mx-dim bg-mx-bg px-2 py-1 text-mx-bright" />
                  <button type="button" disabled={!(tokens[c.id] ?? "").trim() || (!!c.needs_url && !(urls[c.id] ?? "").trim()) || !!busy} data-testid={`${c.id}-connect`}
                    className={btn + "border-mx-green text-mx-green hover:text-mx-bright"}
                    onClick={() => { setBusy(`connect:${c.id}`); send({ type: "connector_connect", id: c.id, token: tokens[c.id], url: urls[c.id] ?? "" }); }}>{busy === `connect:${c.id}` ? "Checking…" : "Connect"}</button>
                </div>
              </div>
            ) : c.id !== "github" ? (
              <div className="mt-2 space-y-2">
                <label className="flex items-center gap-2 text-mx-mid">
                  <input type="checkbox" checked={c.enabled} data-testid={`${c.id}-enabled`} onChange={e => send({ type: "connector_set", id: c.id, enabled: e.target.checked })} />
                  Use in this project
                </label>
                <p className="text-[11px] text-mx-muted">Connected and checked. Reading from {c.name} inside tasks is coming next; the account is saved and ready.</p>
                <button type="button" className="text-xs text-mx-muted underline hover:text-mx-red" onClick={() => send({ type: "connector_disconnect", id: c.id })}>Disconnect {c.name}</button>
              </div>
            ) : (
              <div className="mt-2 space-y-2">
                {c.git && !c.git.ok && (
                  <div className="rounded-sm border border-mx-amber p-2 text-xs text-mx-amber" data-testid="git-missing">
                    <div>{c.git.why} {c.git.install}.</div>
                    <div className="mt-1 flex gap-2">
                      <button type="button" data-testid="install-git" className={btn + "border-mx-amber text-mx-amber hover:text-mx-bright"} onClick={() => send({ type: "install_git" })}>Install git</button>
                      <button type="button" className={btn + "border-mx-dim text-mx-mid hover:text-mx-bright"} onClick={() => send({ type: "git_recheck" })}>Check again</button>
                    </div>
                  </div>
                )}
                {c.status?.is_repo && c.status?.remote && (
                  <div className="space-y-1" data-testid="branch-step">
                    <div className="text-xs text-mx-mid">{result?.branchOffer ? "Linked. Now start working on a branch of your own (main stays as it is):" : "Work on a branch:"}</div>
                    <div className="flex gap-2">
                      <input value={branch} onChange={e => setBranch(e.target.value)} placeholder={c.status.branch && c.status.branch !== "main" && c.status.branch !== "master" ? `on ${c.status.branch}` : "wednesday/my-feature"} data-testid="branch-name"
                        className="min-w-0 flex-1 rounded-sm border border-mx-dim bg-mx-bg px-2 py-1 text-mx-bright" />
                      <button type="button" disabled={!branch.trim() || !!busy || running} data-testid="branch-start"
                        className={btn + "border-mx-green text-mx-green hover:text-mx-bright"}
                        onClick={() => { setBusy("branch"); send({ type: "connector_branch", name: branch.trim() }); }}>{busy === "branch" ? "Switching…" : "Create branch & start"}</button>
                    </div>
                  </div>
                )}
                {c.id === "github" && !(c.status?.is_repo && c.status?.remote) && !c.status?.error && (
                  <div className="space-y-2">
                    <div className="flex overflow-hidden rounded-sm border border-mx-dim text-xs" role="radiogroup" aria-label="Link to">
                      {([["existing", "Existing repository"], ["new", "New repository"]] as const).map(([v, label]) => (
                        <button key={v} type="button" role="radio" aria-checked={linkMode === v} data-testid={`link-mode-${v}`} onClick={() => setLinkMode(v)}
                          className={"flex-1 px-2 py-1 " + (linkMode === v ? "bg-mx-dim text-mx-bright" : "text-mx-muted hover:text-mx-bright")}>{label}</button>
                      ))}
                    </div>
                    {linkMode === "existing" ? (
                      <LinkRepo repos={repos ?? null} busy={busy === "link"} disabled={running} send={send}
                        onLink={repo => { setBusy("link"); send({ type: "connector_link_repo", repo }); }} />
                    ) : (
                      <CreateRepo suggested={c.suggested_name ?? ""} busy={busy === "create"} disabled={running}
                        onCreate={(name, isPrivate) => { setBusy("create"); send({ type: "connector_create_repo", name, private: isPrivate }); }} />
                    )}
                  </div>
                )}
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
                        {c.status?.remote && (
                          <button type="button" disabled={!!busy || running} data-testid="github-pull" title={running ? "Wait for the running task to finish" : "Bring this branch up to date with GitHub"}
                            className={btn + "border-mx-mid text-mx-mid hover:text-mx-bright"}
                            onClick={() => { setBusy("pull"); send({ type: "connector_pull" }); }}>{busy === "pull" ? "Pulling…" : "Pull"}</button>
                        )}
                      </div>
                    )}
                    {result?.id === c.id && result.needsMerge && (
                      <button type="button" disabled={!!busy || running} data-testid="github-pull-merge"
                        className={btn + "border-mx-amber text-mx-amber hover:text-mx-bright"}
                        onClick={() => { setBusy("pull"); send({ type: "connector_pull", merge: true }); }}>Pull and merge</button>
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
