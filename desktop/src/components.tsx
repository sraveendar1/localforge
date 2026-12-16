import type { Approval, Attention, DelegateItem, Item, Message, NoteItem, TaskSummary, Todo, ToolItem } from "./state";
import { ActivityStream } from "./ActivityStream";
import { RichText, renderInline } from "./RichText";

export function ToolCard({ item }: { item: ToolItem }) {
  return (
    <div className="rounded-sm border border-mx-dim bg-mx-panel2 px-3 py-2 text-sm my-1">
      <span className="font-mono font-semibold text-mx-green">{item.name}</span>
      <span className="text-mx-mid ml-2 break-all">{item.summary}</span>
      {item.result === undefined ? (
        <span className="ml-2 animate-pulse text-mx-muted">…</span>
      ) : (
        <details className="mt-1">
          <summary className="cursor-pointer text-xs text-mx-muted">Result</summary>
          <pre className="mt-1 max-h-64 overflow-auto whitespace-pre-wrap font-mono text-[10px] text-mx-muted">{item.result}</pre>
        </details>
      )}
    </div>
  );
}

export function DelegateCard({ item }: { item: DelegateItem }) {
  const paid = item.runtime === "api" || item.runtime === "cli";
  const provider = item.provider ? item.provider[0].toUpperCase() + item.provider.slice(1) : "";
  return (
    <div className="rounded-sm border border-mx-dim bg-mx-panel2 px-3 py-2 text-sm my-1" data-testid="delegate-card">
      <span className="text-mx-mid">{paid ? "Paid model " : "Local model "}</span>
      <span className={"font-mono font-semibold " + (paid ? "text-mx-amber" : "text-mx-green")}>{item.model}</span>
      {paid && <span className="ml-2 text-xs text-mx-muted">{`${provider} ${item.runtime === "cli" ? "login" : "API key"}`.trim()}</span>}
      <span className={"text-xs text-mx-muted ml-2" + (item.done ? "" : " animate-pulse")}>
        {item.done ? `done · ${item.tokens ?? 0} tokens · ${(item.seconds ?? 0).toFixed(1)} s` : `writing…`}
      </span>
      <details>
        <summary className="cursor-pointer text-xs text-mx-muted">Output</summary>
        <pre className="mt-1 max-h-64 overflow-auto whitespace-pre-wrap text-xs text-mx-muted">{item.output}</pre>
      </details>
    </div>
  );
}

export function NoteLine({ item }: { item: NoteItem }) {
  return <div className="my-1 text-xs italic text-mx-muted">{item.text}</div>;
}

export function ItemView({ item }: { item: Item }) {
  switch (item.kind) {
    case "tool":
      return <ToolCard item={item} />;
    case "delegate":
      return <DelegateCard item={item} />;
    case "note":
      return <NoteLine item={item} />;
  }
}

function diffLineClass(line: string): string {
  if (line.startsWith("+++") || line.startsWith("---")) return "text-mx-muted";
  if (line.startsWith("+")) return "bg-mx-panel2 text-mx-bright";
  if (line.startsWith("-")) return "bg-mx-panel text-mx-red";
  if (line.startsWith("@@")) return "text-mx-mid";
  return "text-mx-muted";
}

export function DiffView({ text }: { text: string }) {
  return (
    <div className="max-h-80 overflow-auto rounded-sm border border-mx-dim bg-mx-panel font-mono text-xs">
      {text.split("\n").map((line, i) => (
        <div key={i} className={diffLineClass(line) + " whitespace-pre px-2"}>{line || " "}</div>
      ))}
    </div>
  );
}

export function ApprovalPanel({ approvals, onDecide }: { approvals: Approval[]; onDecide: (id: string, decision: "approve" | "decline" | "always") => void }) {
  if (approvals.length === 0) return null;
  const a = approvals[0];
  return (
    <div className="m-3 rounded-sm border border-mx-amber bg-mx-panel2 p-3" role="alertdialog" aria-label="Needs your approval" data-testid="approval">
      <div className="mb-1 text-xs font-semibold uppercase tracking-wide text-mx-amber">● Needs your approval</div>
      <div className="flex items-center">
        <span className={"font-semibold " + (a.kind === "push" && a.title.startsWith("⚠") ? "text-mx-red" : "text-mx-amber")}>{a.title}</span>
        <span className="ml-2 rounded-sm border border-mx-amber bg-mx-bg px-1.5 py-0.5 text-xs text-mx-amber">{a.kind}</span>
        {approvals.length > 1 && <span className="text-xs text-mx-muted ml-auto">+{approvals.length - 1} more pending</span>}
      </div>
      {a.kind === "desktop_input" && <div className="mt-1 text-xs text-mx-muted">Wednesday will do this in another app on your computer. It's asked every time, even in GodMode. Stop, or moving the mouse, cancels it.</div>}
      {a.preview && <img src={a.preview} alt="The area this will affect" className="mt-2 max-h-56 rounded-sm border border-mx-dim" data-testid="approval-preview" />}
      {a.detail && <div className="mt-2">{a.kind === "desktop_input" ? <pre className="whitespace-pre-wrap text-sm text-mx-green">{a.detail}</pre> : <DiffView text={a.detail} />}</div>}
      <div className="mt-3 flex gap-2">
        <button onClick={() => onDecide(a.id, "approve")} className="rounded-sm border border-mx-mid bg-transparent px-3 py-1 text-sm text-mx-green hover:border-mx-bright hover:text-mx-bright">{a.kind === "desktop_input" ? "Allow once" : "Approve"}</button>
        {a.kind !== "delete" && a.kind !== "push" && a.alwaysOk !== false && <button onClick={() => onDecide(a.id, "always")} className="rounded-sm border border-mx-dim bg-transparent px-3 py-1 text-sm text-mx-mid hover:border-mx-mid hover:text-mx-bright">Always allow</button>}
        <button onClick={() => onDecide(a.id, "decline")} className="rounded-sm border border-mx-red bg-transparent px-3 py-1 text-sm text-mx-red hover:border-mx-bright hover:text-mx-bright">Decline</button>
      </div>
    </div>
  );
}

// The plan is the current task's own steps; requests typed while it runs wait in the queue and
// are listed under it as "Up next", so nothing sent is ever out of sight.
export function TodoList({ todos, queued = [] }: { todos: Todo[]; queued?: string[] }) {
  return (
    <div className="space-y-2" data-testid="plan">
      {todos.length === 0 ? (
        <p className="text-xs text-mx-muted">No plan yet — it appears once a task has more than a couple of steps.</p>
      ) : (
        <ul className="space-y-1 text-xs">
          {todos.map((todo, i) => (
            <li key={i} className="flex gap-2">
              <span className={todo.status === "pending" ? "text-mx-muted" : todo.status === "in_progress" ? "text-mx-amber" : "text-mx-green"}>{todo.status === "completed" ? "●" : todo.status === "in_progress" ? "◐" : "○"}</span>
              <span className={todo.status === "completed" ? "line-through text-mx-muted" : ""}>{todo.content}</span>
            </li>
          ))}
        </ul>
      )}
      {queued.length > 0 && (
        <div data-testid="plan-up-next">
          <h3 className="text-[11px] uppercase tracking-wide text-mx-mid">Up next ({queued.length})</h3>
          <ul className="mt-1 space-y-1 text-xs">
            {queued.map((q, i) => (
              <li key={i} className="flex gap-2 text-mx-muted"><span aria-hidden>{i + 1}.</span><span className="min-w-0 break-words">{q}</span></li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}

function took(seconds: number): string {
  if (seconds >= 60) return ` in ${Math.floor(seconds / 60)}m ${String(Math.floor(seconds % 60)).padStart(2, "0")}s`;
  return seconds >= 1 ? ` in ${Math.round(seconds)}s` : "";
}

// Shown after every task: what it did and what went wrong -- the desktop
// counterpart of the terminal's "Summary" panel.
export function TaskSummaryCard({ summary: s }: { summary: TaskSummary }) {
  const heading = s.outcome === "failed" ? "Failed" : s.outcome === "stopped" ? "Stopped" : "Done";
  const tone = s.outcome === "failed" ? "border-mx-red text-mx-red" : s.outcome === "stopped" ? "border-mx-amber text-mx-amber" : "border-mx-dim text-mx-green";
  const byModel: { [m: string]: number } = {};
  for (const d of s.delegations) byModel[d.model || "a local model"] = (byModel[d.model || "a local model"] ?? 0) + 1;
  const looked = [s.reads ? `looked through the project ${s.reads} time${s.reads === 1 ? "" : "s"}` : "", s.web ? `searched the web ${s.web} time${s.web === 1 ? "" : "s"}` : ""].filter(Boolean);
  return (
    <div className={`my-2 max-w-[90%] rounded-sm border bg-mx-panel2 px-3 py-2 text-sm ${tone.split(" ")[0]}`} role="region" aria-label="Task summary">
      <div className={`font-semibold ${tone.split(" ")[1]}`}>
        {heading}{took(s.durationS)} · {s.steps} step{s.steps === 1 ? "" : "s"}
      </div>
      <div className="mt-1 space-y-1 text-xs text-mx-mid">
        {s.files.length > 0 && (
          <div>
            <div className="text-mx-muted">Files changed</div>
            <ul className="ml-3 list-disc font-mono">
              {s.files.map((f, i) => (
                <li key={i}>{f.action.toLowerCase()} {f.path}{f.by && <span className="text-mx-muted"> (written by {f.by})</span>}</li>
              ))}
            </ul>
          </div>
        )}
        {s.delegations.length > 0 && <div><span className="text-mx-muted">Delegated to </span>{Object.entries(byModel).map(([m, n]) => `${m} ×${n}`).join(", ")}</div>}
        {s.commands.length > 0 && (
          <div>
            <div className="text-mx-muted">Commands run</div>
            <ul className="ml-3 font-mono">
              {s.commands.map((c, i) => (
                <li key={i} className={"truncate " + (c.ok ? "" : "text-mx-red")} title={c.command}>{c.ok ? "✓" : "✗"} {c.command}</li>
              ))}
            </ul>
          </div>
        )}
        {looked.length > 0 && <div className="text-mx-muted">Also {looked.join(" and ")}.</div>}
        {s.declined.length > 0 && (
          <div>
            <div className="text-mx-muted">You declined</div>
            <ul className="ml-3 list-disc font-mono">{s.declined.map((d, i) => <li key={i}>{d.what}</li>)}</ul>
          </div>
        )}
        {s.steps > 0 && s.files.length === 0 && s.commands.length === 0 && s.delegations.length === 0 && looked.length === 0 && (
          <div className="text-mx-muted">No files were changed and no commands were run.</div>
        )}
        {s.problems.some(p => !p.advisory) && (
          <div data-testid="summary-problems">
            <div className="text-mx-red">Problems</div>
            <ul className="ml-3 space-y-1 text-mx-red">
              {s.problems.filter(p => !p.advisory).map((p, i) => (
                <li key={i} className="whitespace-pre-wrap">
                  ✗ {p.plain ?? `${p.what}: ${p.error}`}{p.recovered && <span className="text-mx-muted"> (recovered)</span>}
                  {p.plain && (
                    <details className="text-mx-muted">
                      <summary className="cursor-pointer text-[11px]">Details</summary>
                      <pre className="mt-1 max-h-40 overflow-auto whitespace-pre-wrap font-mono text-[10px]">{p.what}: {p.error}</pre>
                    </details>
                  )}
                </li>
              ))}
            </ul>
          </div>
        )}
        {s.problems.some(p => p.advisory) && (
          <div data-testid="summary-notes">
            <div className="text-mx-amber">Review notes <span className="text-mx-muted">(the checking model's opinion; the files were still written)</span></div>
            <ul className="ml-3 space-y-1 text-mx-amber">
              {s.problems.filter(p => p.advisory).map((p, i) => (
                <li key={i} className="whitespace-pre-wrap">
                  ! {p.plain ?? `${p.what}: ${p.error}`}
                  <details className="text-mx-muted">
                    <summary className="cursor-pointer text-[11px]">Details</summary>
                    <pre className="mt-1 max-h-40 overflow-auto whitespace-pre-wrap font-mono text-[10px]">{p.what}: {p.error}</pre>
                  </details>
                </li>
              ))}
            </ul>
          </div>
        )}
        {s.error && (
          <div className="whitespace-pre-wrap text-mx-red" data-testid="summary-error">
            {s.plainError ?? s.error}
            {s.plainError && s.plainError !== s.error && (
              <details className="text-mx-muted">
                <summary className="cursor-pointer text-[11px]">Details</summary>
                <pre className="mt-1 max-h-40 overflow-auto whitespace-pre-wrap font-mono text-[10px]">{s.error}</pre>
              </details>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

// A plan the orchestrator proposes before building anything. Shown even with Auto-approve on:
// nothing is built until it's approved here (or by replying "go ahead").
export function PlanCard({ text, onAction }: { text: string; onAction?: (action: "approve" | "cancel") => void }) {
  const lines = text.split("\n").filter((l, i) => !(i === 0 && /proposed plan/i.test(l)));
  const inline = (line: string) => renderInline(line);
  return (
    <div className="mt-1 rounded-sm border border-mx-amber bg-mx-panel2 px-3 py-2" role="status" data-testid="plan-card">
      <div className="mb-1 text-xs font-semibold uppercase tracking-wide text-mx-amber">{onAction ? "● Proposed plan — approve before anything is built" : "● Plan"}</div>
      <div className="space-y-0.5 leading-relaxed">{lines.map((l, i) => (l.trim() ? <div key={i} className="whitespace-pre-wrap">{inline(l)}</div> : null))}</div>
      {onAction && (
        <div className="mt-2 flex flex-wrap items-center gap-2">
          <button className="rounded-sm border border-mx-green px-3 py-1 text-xs font-semibold text-mx-green hover:border-mx-bright hover:text-mx-bright" onClick={() => onAction("approve")}>Approve &amp; build</button>
          <span className="text-[11px] text-mx-muted">or type what to change in the box below</span>
          <button className="ml-auto rounded-sm border border-mx-red px-2 py-1 text-xs text-mx-red hover:border-mx-bright hover:text-mx-bright" onClick={() => onAction("cancel")}>Cancel</button>
        </div>
      )}
    </div>
  );
}

// Something failed and needs the user: what it was, the evidence, and one click to carry on. Shown in
// orange like "needs your input"; each button sends a message as if typed, so typing works too.
export function AttentionCard({ a, onSay, live }: { a: Attention; onSay?: (text: string) => void; live: boolean }) {
  return (
    <div className="my-2 max-w-[90%] rounded-sm border border-mx-amber bg-mx-panel2 px-3 py-2" role="alert" data-testid="attention">
      <div className="text-xs font-semibold uppercase tracking-wide text-mx-amber">⚠ Needs your attention</div>
      <div className="mt-1 text-sm text-mx-bright">{a.title}</div>
      {a.detail && <div className="mt-1 text-xs text-mx-mid"><RichText text={a.detail} /></div>}
      {a.output && (
        <details className="mt-2" open={a.output.length < 600}>
          <summary className="cursor-pointer text-[11px] text-mx-muted">What failed</summary>
          <pre className="mt-1 max-h-56 overflow-auto whitespace-pre-wrap rounded-sm bg-mx-bg p-2 font-mono text-[10px] text-mx-mid" data-testid="attention-output">{a.output}</pre>
        </details>
      )}
      {live && onSay && (
        <div className="mt-2 flex flex-wrap items-center gap-2">
          {a.actions.map(x => (
            <button key={x.label} type="button" onClick={() => onSay(x.message)} data-testid="attention-action"
              className="rounded-sm border border-mx-amber px-2 py-0.5 text-xs text-mx-amber hover:text-mx-bright">{x.label}</button>
          ))}
          <span className="text-[11px] text-mx-muted">or type what to do instead.</span>
        </div>
      )}
    </div>
  );
}

export function MessageView({ message, thinking, awaitingInput = false, onPlan, onSay, live = false }: { message: Message; thinking: boolean; awaitingInput?: boolean; onPlan?: (action: "approve" | "cancel") => void; onSay?: (text: string) => void; live?: boolean }) {
  switch (message.role) {
    case "user":
      return (
        <div className="flex justify-end my-2">
          <div className="max-w-[80%] whitespace-pre-wrap rounded-sm border border-mx-dim bg-mx-panel2 px-4 py-2 text-sm leading-relaxed text-mx-bright">
            {message.imageDataUrl && (
              <img src={message.imageDataUrl} alt="attached" className="mb-2 max-h-48 rounded-sm border border-mx-dim" />
            )}
            {message.text}
          </div>
        </div>
      );
    case "error":
      return (
        <div className="my-2 whitespace-pre-wrap rounded-sm border border-mx-red bg-mx-panel2 px-3 py-2 text-sm text-mx-red" role="alert">
          <RichText text={message.text} />
          {message.detail && (
            <details className="text-mx-muted">
              <summary className="cursor-pointer text-[11px]">Details</summary>
              <pre className="mt-1 max-h-40 overflow-auto whitespace-pre-wrap font-mono text-[10px]">{message.detail}</pre>
            </details>
          )}
        </div>
      );
    case "system":
      return (
        <div className="my-2 max-w-[90%] whitespace-pre-wrap rounded-sm border border-mx-dim bg-mx-panel2 px-3 py-2 font-mono text-xs text-mx-mid"><RichText text={message.text} /></div>
      );
    case "summary":
      return message.summary ? <TaskSummaryCard summary={message.summary} /> : null;
    case "attention":
      return message.attention ? <AttentionCard a={message.attention} onSay={onSay} live={live} /> : null;
    case "assistant":
      return (
        <div className="my-2 max-w-[90%]">
          <ActivityStream items={message.items} open={thinking} round={message.round} />
          {message.text && message.plan ? (
            <PlanCard text={message.text} onAction={onPlan} />
          ) : message.text && awaitingInput ? (
            <div className="mt-1 rounded-sm border border-mx-amber bg-mx-panel2 px-3 py-2" role="status" data-testid="needs-input">
              <div className="mb-1 text-xs font-semibold uppercase tracking-wide text-mx-amber">● Needs your input</div>
              <RichText className="text-sm leading-relaxed text-mx-amber" text={message.text} />
              <div className="mt-1 text-[11px] text-mx-muted">Type your answer in the box below.</div>
            </div>
          ) : (
            message.text && <RichText className="mt-1 text-sm leading-relaxed" text={message.text} />
          )}
          {!message.text && thinking && <div className="animate-pulse text-sm text-mx-muted">Thinking…{message.round ? ` round ${message.round}` : ""}</div>}
        </div>
      );
  }
}
