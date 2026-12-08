import { createContext, Fragment, useContext, useEffect, useRef, useState } from "react";
import { BudgetLine } from "./BudgetLine";
import { ProviderCard } from "./SetupScreen";
import { DecisionRow } from "./ModelsPanel";
import { ChecksList, Primary, ProviderTiles, StepStrip } from "./SetupWidgets";
import { OllamaSetup } from "./OllamaSetup";
import type { Tile } from "./SetupWidgets";
import type { BudgetRow, ChatState, DelegateOptions, PullState } from "./state";

const TASKS: [string, string, string][] = [
  ["coding", "Coding", "Writes and edits source code"],
  ["docs", "Writing & docs", "READMEs, comments, documentation"],
  ["general", "General", "Everything else that's text"],
  ["image", "Images", "Paid image models only (no local one yet)"],
  ["video", "Video", "Not available yet"],
];

// One small question per screen. The strip above groups them into four phases so it stays short;
// "Step n of 8" says exactly where you are.
const PHASES = ["Get ready", "Planner", "Writers", "Finish"] as const;
export const STEPS = [
  { phase: 0, title: "Get this computer ready", headline: "First, get this computer ready" },
  { phase: 1, title: "Your paid model", headline: "Choose your paid model" },
  { phase: 1, title: "Connect", headline: "Connect it" },
  { phase: 1, title: "Planning model", headline: "Which model should plan your work?" },
  { phase: 2, title: "How writers are chosen", headline: "Who should write the code?" },
  { phase: 2, title: "Writer models", headline: "The models that do the writing" },
  { phase: 3, title: "Approvals", headline: "How should changes be approved?" },
  { phase: 3, title: "Check and start", headline: "Check it, then start building" },
] as const;
const S = { ready: 0, source: 1, connect: 2, model: 3, writersMode: 4, writers: 5, approvals: 6, review: 7 } as const;
// The short "why this step matters" beside each question.
const WHY: string[] = [
  "The free models that write your code run through Ollama. Installing it once is all it takes.",
  "Your paid model is the brain: it plans, hands out the work and checks it. It reads a lot but writes little, so it stays cheap. No paid model? The free ones can plan too.",
  "A subscription login uses what you already pay for; an API key is billed per use. Either is checked before it's saved, and stays on this computer.",
  "Bigger models plan better; smaller ones are faster and cheaper. You can change this any time.",
  "The writers do the heavy lifting on this computer, for free. Automatic picks what runs well here.",
  "Anything not downloaded yet downloads the first time it's needed, or now if you like.",
  "Either way, you approve a plan before anything is built.",
  "Fix anything marked ✕, or start anyway and fix it later.",
];
const WHY_FREE = "Ollama runs the free models. LocalForge can choose and download the right ones for this computer, or you can pick them yourself.";
// Callers still say 0 = the planner, 1 = the writers, 2 = review.
function firstStep(start: number, mode: "new" | "edit", row: string | null): number {
  if (start >= 2) return S.review;
  if (start === 1) return row ? S.writers : S.writersMode;
  return mode === "edit" ? S.source : S.ready;
}
// The paid models offered by name, by the name people know them by. No vendor is pre-selected.
const NAMES: { [id: string]: string } = { anthropic: "Claude", openai: "OpenAI", gemini: "Gemini", local: "Open-weight" };
const MAKERS: { [id: string]: string } = { anthropic: "by Anthropic", openai: "GPT models", gemini: "by Google" };
const MARKS: { [id: string]: string } = { anthropic: "C", openai: "O", gemini: "G", local: "Lo" };
const TAGS: { [id: string]: string } = { anthropic: "Login or API key", openai: "Login or API key", gemini: "API key", local: "Free · runs here" };

function gb(n: number | null | undefined): string {
  return typeof n === "number" ? `${n >= 10 ? n.toFixed(0) : n.toFixed(1)} GB` : "";
}

// Lets any download's progress line offer Cancel without passing `send` through every component.
const CancelPull = createContext<((name: string) => void) | null>(null);

// What an open-weight model is good for (Planning, Coding, Writing & docs, General), as small tags.
function RoleTags({ roles }: { roles?: string[] }) {
  if (!roles || roles.length === 0) return null;
  return (
    <span className="ml-1.5 inline-flex flex-wrap gap-1 align-middle" data-testid="role-tags">
      {roles.map(r => (
        <span key={r} className={"rounded-sm border px-1 text-[10px] leading-4 " + (r.startsWith("Recommended") ? "border-mx-green text-mx-bright" : r.startsWith("Planning") ? "border-mx-mid text-mx-green" : "border-mx-dim text-mx-muted")}>{r}</span>
      ))}
    </span>
  );
}

// It can run here, but slowly, or not beside the other models in use: said up front, never a refusal.
function SpeedWarning({ text }: { text?: string | null }) {
  if (!text) return null;
  return <p className="px-2 pb-1 text-[11px] text-mx-amber" data-testid="speed-warning">⚠ {text}</p>;
}

// One download's progress or its outcome. A refusal (the model isn't recommended for
// this machine) reads as a refusal, in red, and nothing was downloaded.
function PullStatus({ pull }: { pull: PullState | undefined }) {
  const cancel = useContext(CancelPull);
  if (!pull) return null;
  if (pull.done) {
    return (
      <p role={pull.ok ? "status" : "alert"} className={"mt-1 text-xs " + (pull.ok ? "text-mx-green" : pull.cancelled ? "text-mx-muted" : "text-mx-red")} data-testid="pull-result">
        {pull.message}
      </p>
    );
  }
  const pct = pull.total ? Math.min(100, Math.round(((pull.completed ?? 0) * 100) / pull.total)) : null;
  return (
    <div className="mt-1" data-testid="pull-progress">
      <div className="h-1.5 w-full overflow-hidden rounded-sm bg-mx-dim/50">
        <div className="h-full bg-mx-green transition-all" style={{ width: `${pct ?? 3}%` }} />
      </div>
      <div className="mt-0.5 text-[11px] text-mx-muted">
        {pull.status === "starting" || !pull.status ? "Starting the download…" : pull.status}
        {pct !== null && ` · ${pct}%`}
        {pull.total ? ` · ${gb((pull.completed ?? 0) / 1e9)} of ${gb(pull.total / 1e9)}` : ""}
        {cancel && pull.name && (
          <button type="button" data-testid="pull-cancel" onClick={() => cancel(pull.name!)} className="ml-2 text-mx-amber underline hover:text-mx-bright">Cancel download</button>
        )}
      </div>
    </div>
  );
}

const isPulling = (p: PullState | undefined) => !!p && !p.done;
// A download's state, but only where it was asked for: a refusal under the orchestrator list
// mustn't turn up under a task row for the same model.
const pullOf = (pulls: ChatState["pulls"], name: string, ctx: string): PullState | undefined => (pulls[name]?.ctx === ctx ? pulls[name] : undefined);

// A text box for a model name, with a button that downloads it (if needed) and uses it.
// The tag the backend downloads under (it adds :latest, and ignores an ollama/ prefix).
const normalizeName = (raw: string) => {
  const n = raw.trim().replace(/^ollama(_chat)?\//, "");
  return n.includes(":") ? n : `${n}:latest`;
};

function TypedModel({
  placeholder,
  label,
  buttonLabel,
  disabled,
  onSubmit,
  pulls,
  ctx = "",
}: {
  placeholder: string;
  label: string;
  buttonLabel: string;
  disabled: boolean;
  onSubmit: (name: string) => void;
  pulls?: ChatState["pulls"];  // when the name is a download, its progress and outcome show underneath
  ctx?: string;
}) {
  const [name, setName] = useState("");
  const [submitted, setSubmitted] = useState("");
  return (
    <div>
      <form
        className="flex items-center gap-2"
        onSubmit={e => { e.preventDefault(); if (name.trim() && !disabled) { setSubmitted(name.trim()); onSubmit(name.trim()); } }}
      >
        <input
          type="text"
          value={name}
          onChange={e => setName(e.target.value)}
          placeholder={placeholder}
          aria-label={label}
          spellCheck={false}
          autoComplete="off"
          className="min-w-0 flex-1 rounded-sm border border-mx-dim bg-mx-panel px-2 py-1 text-xs text-mx-mid"
        />
        <button
          type="submit"
          disabled={disabled || !name.trim()}
          className="shrink-0 rounded-sm border border-mx-mid px-3 py-1 text-xs text-mx-green hover:border-mx-bright hover:text-mx-bright disabled:border-mx-dim disabled:text-mx-muted"
        >
          {buttonLabel}
        </button>
      </form>
      {pulls && submitted && <PullStatus pull={pullOf(pulls, normalizeName(submitted), ctx)} />}
    </div>
  );
}

// The models a provider offers, directly under its card: pick the one that plans. Appears once the
// provider can be used, and scrolls into view when it first does so it's never missed.
function ProviderModels({
  provider,
  label,
  options,
  current,
  disabled,
  placeholder,
  onChoose,
  onTyped,
}: {
  provider: string;
  label: string;
  options: ChatState["orchestratorOptions"];
  current: string;
  disabled: boolean;
  placeholder: string;
  onChoose: (id: string) => void;
  onTyped: (id: string) => void;
}) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => { ref.current?.scrollIntoView({ block: "nearest", behavior: "smooth" }); }, []);
  const vias = [...new Set(options.map(o => o.via))];
  return (
    <div ref={ref} className="ml-3 mt-1 rounded-sm border-l-2 border-mx-mid bg-mx-panel2 p-3" data-testid={`models-${provider}`}>
      <div className="font-semibold text-mx-bright">Pick the model that plans</div>
      {vias.map(via => (
        <div key={via} className="mt-1">
          {vias.length > 1 && <div className="text-[10px] uppercase tracking-wide text-mx-muted">{via === "login" ? "With your login" : "With your API key"}</div>}
          {options.filter(o => o.via === via).map(o => (
            <button
              key={o.id}
              type="button"
              disabled={disabled}
              aria-pressed={o.id === current}
              onClick={() => onChoose(o.id)}
              className={"flex w-full items-center gap-2 rounded-sm px-2 py-1 text-left text-xs hover:bg-mx-dim/40 " + (o.id === current ? "text-mx-green" : "text-mx-mid")}
            >
              <span aria-hidden>{o.id === current ? "●" : "○"}</span>
              <span className="min-w-0 flex-1 truncate">{o.id}</span>
            </button>
          ))}
        </div>
      ))}
      <div className="mt-2">
        <TypedModel placeholder={`Other ${label.split(" ")[0]} model id, e.g. ${placeholder}`} label={`Other ${label.split(" ")[0]} model id`} buttonLabel="Use" disabled={disabled} onSubmit={onTyped} />
      </div>
    </div>
  );
}

type Props = {
  chat: ChatState;
  send: (obj: object) => void;
  mode: "new" | "edit";
  startStep?: number;        // 0 = the planner, 1 = the writers
  startRow?: string | null;  // a task type whose choices should already be open
  onClose: () => void;   // the ✕ / Close: leave without saving anything more
  onFinish: () => void;  // Start / Save: write the project's models file and carry on
};

// The guided model setup, in the centre of the window: shown for a project that has no
// saved models yet (right after "Trust this folder"), and again whenever "Change models…"
// is clicked. Everything about choosing a model -- including why one is refused and
// downloads with their progress -- reads here, not in a side panel.
export function ModelWizard({ chat, send, mode, startStep = 0, startRow = null, onClose, onFinish }: Props) {
  const setup = chat.setup;
  const [step, setStep] = useState(() => firstStep(startStep, mode, startRow));
  const [maxStep, setMaxStep] = useState(() => (mode === "edit" ? 7 : firstStep(startStep, mode, startRow)));  // how far the steps list lets you jump
  useEffect(() => { setMaxStep(m => Math.max(m, step)); }, [step]);
  const [busy, setBusy] = useState<string | null>(null);
  const [wantAdvanced, setWantAdvanced] = useState(!!startRow);
  const [tried, setTried] = useState<string | null>(null);  // an installed model that was picked but can't run here: say why, right under it
  const [open, setOpen] = useState<string | null>(startRow);  // the task row whose choices are showing
  const result = chat.setupResult;
  useEffect(() => { setBusy(null); }, [result?.n]);
  // Whatever was asked, the screen never stays locked waiting for an answer that doesn't come.
  useEffect(() => {
    if (busy === null) return;
    const t = setTimeout(() => setBusy(null), 30000);
    return () => clearTimeout(t);
  }, [busy]);
  // Answers (a refusal, a saved key) show at the top, above whatever step is open, and are
  // cleared when the step changes; one from before this screen opened never shows.
  const [dismissedN, setDismissedN] = useState(result?.n ?? 0);

  const connected = chat.connected;
  const anyPull = Object.values(chat.pulls).some(isPulling);
  const disabled = !connected || busy !== null;
  const targets = chat.localModelTargets;
  const pinned = TASKS.filter(([m]) => targets[m] && targets[m].target !== "auto");
  const advanced = wantAdvanced || pinned.length > 0;

  const [confirmReset, setConfirmReset] = useState(false);
  const [showOthers, setShowOthers] = useState(false);  // the planner step: models other than the recommended one
  // How changes are approved. A new project has to answer this (nothing is pre-selected); changing
  // models later shows the current setting.
  const [approval, setApproval] = useState<"manual" | "auto" | null>(mode === "edit" ? (chat.autoApprove ? "auto" : "manual") : null);
  const chooseApproval = (value: "manual" | "auto") => { setApproval(value); send({ type: "set_auto", enabled: value === "auto" }); };
  const [picked, setPicked] = useState<string | null>(null);  // the provider tile whose details are showing
  // The review step runs the setup check each time it is reached (a download may have finished since).
  useEffect(() => {
    if (step === S.review) send({ type: "setup_checks_request" });
    if (step === S.writersMode || step === S.writers) send({ type: "advanced_model_request" });
  }, [step]);  // eslint-disable-line react-hooks/exhaustive-deps

  // Fresh data whenever the wizard opens (a model pulled or key added since).
  useEffect(() => {
    send({ type: "setup_status_request" });
    send({ type: "orchestrator_options_request" });
    send({ type: "advanced_model_request" });
    send({ type: "budget_request" });
    if (startRow) send({ type: "delegate_options_request", modality: startRow });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  if (!setup) return <div className="p-6 text-sm text-mx-muted">Looking at this computer…</div>;

  const needsOrchestrator = setup.needsSetup;
  const ollama = setup.ollama;

  const pull = (model: string, use_as: object | undefined, ctx: string) => send({ type: "pull_model", model, use_as, ctx });

  // Switching to Automatic used to silently reset every pinned model at once. Models you chose
  // are only reset after you confirm it; changing one at a time is done with its own Change button.
  function chooseMode(next: "auto" | "advanced") {
    setOpen(null);
    if (next === "advanced") { setConfirmReset(false); return setWantAdvanced(true); }
    if (pinned.length > 0) return setConfirmReset(true);
    setWantAdvanced(false);
  }
  function resetAll() {
    setConfirmReset(false);
    setWantAdvanced(false);
    for (const [m] of pinned) send({ type: "set_delegate_target", modality: m, target: "auto", inline: true });
  }

  function toggleRow(modality: string) {
    if (open === modality) return setOpen(null);
    setOpen(modality);
    send({ type: "delegate_options_request", modality });  // asked each time, so a new download or key is in the list
  }

  const stepper = <StepStrip titles={PHASES} step={STEPS[step].phase} />;

  // ---- step 1: the orchestrator -------------------------------------------------
  // A provider's models appear right under its own card once it can be used (a key is saved or
  // its login chosen), so choosing one is the next thing you see, not a list further down.
  const optionsFor = (provider: string) => chat.orchestratorOptions.filter(o => o.provider === provider);
  const localOptions = optionsFor("local");
  const modelPlaceholder: { [provider: string]: string } = { anthropic: "claude-sonnet-5-5", openai: "gpt-5", gemini: "gemini/gemini-2.5-pro" };
  const planning = !needsOrchestrator;

  const providerOfModel = (model: string) => setup.providers.find(p => optionsFor(p.id).some(o => o.id === model))?.id ?? (model.startsWith("ollama") ? "local" : null);
  const planner = planning ? providerOfModel(chat.model) : null;
  // Only what you chose (now, or the model already planning) is selected: no vendor is assumed.
  const pickedId: string | null = picked ?? planner ?? null;
  const tiles: Tile[] = [
    ...setup.providers.map<Tile>(p => {
      const usable = p.keySet || optionsFor(p.id).length > 0;
      return {
        id: p.id, mark: MARKS[p.id] ?? p.label.slice(0, 2), label: NAMES[p.id] ?? p.label.replace(/\s*\(.*\)$/, ""), tag: `${MAKERS[p.id] ? MAKERS[p.id] + " · " : ""}${TAGS[p.id] ?? ""}`,
        status: planner === p.id ? "active" : usable ? "ready" : "off",
        statusText: planner === p.id ? "planning" : p.keySet ? "key saved" : usable ? "signed in" : "not connected",
      };
    }),
  ];
  const pickedProvider = setup.providers.find(p => p.id === pickedId);

  const pickedUsable = pickedId === "local" ? ollama.running : !!pickedProvider && (pickedProvider.keySet || optionsFor(pickedProvider.id).length > 0);
  const pickedLabel = pickedId === "local" ? "Open-weight models" : pickedId ? (NAMES[pickedId] ?? (pickedProvider?.label ?? pickedId).replace(/\s*\(.*\)$/, "")) : "your paid model";

  // ---- get ready: Ollama runs the free models (the writers, and a local planner) ------------
  const stepReady = (
    <div className="space-y-4" data-testid="wizard-ready">
      <p className="text-sm text-mx-mid">
        LocalForge pairs a planning model with free models that run on this computer and do the writing. Those free models run through Ollama.
      </p>
      {chat.systemStats && chat.systemStats.hardware.ram_gb > 0 && (
        <div className="rounded-sm border border-mx-dim bg-mx-panel2 p-3 text-xs" data-testid="ready-hardware">
          <div className="font-semibold text-mx-bright">This computer</div>
          <div className="mt-1 text-mx-mid">
            {chat.systemStats.hardware.ram_gb.toFixed(0)} GB memory · {chat.systemStats.hardware.free_disk_gb.toFixed(0)} GB free disk
            {chat.systemStats.hardware.gpus.length > 0 ? ` · ${chat.systemStats.hardware.gpus.map(g => g.name).join(", ")}` : ""}
          </div>
          <div className="mt-0.5 text-mx-muted">Models are only suggested if they run well within this.</div>
        </div>
      )}
      <div className="rounded-sm border border-mx-dim bg-mx-panel2 p-3">
        <div className="font-semibold text-mx-bright">Ollama</div>
        {ollama.running && !(chat.ollamaInstall && !["done", "failed"].includes(chat.ollamaInstall.state)) ? (
          <p className="mt-1 text-xs text-mx-green" data-testid="ready-ok">✓ Installed and running. Nothing to do here.</p>
        ) : (
          <div className="mt-1"><OllamaSetup ollama={ollama} progress={chat.ollamaInstall} send={send} /></div>
        )}
      </div>
      {!ollama.running && <p className="text-xs text-mx-muted">You can also do this later: a paid planner works without it, but the writing steps need it.</p>}
    </div>
  );

  // ---- where planning comes from ------------------------------------------------------
  const stepSource = (
    <div className="space-y-4">
      <p className="text-sm text-mx-mid">
        Your paid model plans the work: it reads your request, writes the plan you approve, hands the writing to the free models on this
        computer and checks the result. Pick the one you have an account or subscription with.
      </p>
      <ProviderTiles tiles={tiles} picked={pickedId ?? ""} onPick={id => { setPicked(id); setTried(null); go(S.connect); }} />
      <button type="button" data-testid="pick-local" aria-pressed={pickedId === "local"}
        onClick={() => { setPicked("local"); setTried(null); go(S.connect); }}
        className={"flex w-full items-center justify-between gap-3 rounded-sm border p-3 text-left " + (pickedId === "local" ? "border-mx-bright bg-mx-dim/30" : "border-mx-dim bg-mx-panel2 hover:border-mx-mid")}>
        <span>
          <span className="block text-sm font-semibold text-mx-green">I don't have a paid model</span>
          <span className="mt-0.5 block text-[11px] text-mx-muted">Use free open-weight models on this computer instead. LocalForge can pick and set them all up for you (slower, and small models plan less reliably).</span>
        </span>
        <span aria-hidden className="shrink-0 text-mx-green">→</span>
      </button>
    </div>
  );

  // ---- connect it -------------------------------------------------------------------------
  const stepConnect = (
    <div className="space-y-3" data-testid="wizard-providers">
      {pickedProvider ? (
        <>
          <p className="text-sm text-mx-mid">
            Sign in with your {pickedLabel} subscription, or paste an API key. Keys are checked with {pickedLabel.split(" ")[0]} and stay on this computer.{" "}
            <button type="button" data-testid="pick-another" onClick={() => go(S.source)} className="text-xs text-mx-green underline hover:text-mx-bright">Choose a different paid model</button>
          </p>
          <ProviderCard
            provider={pickedProvider}
            busy={busy}
            disabled={disabled}
            onKey={key => { setBusy(`key:${pickedProvider.id}`); send({ type: "save_api_key", provider: pickedProvider.id, key }); }}
            onLogin={() => { setBusy(`login:${pickedProvider.id}`); send({ type: "setup_use_login", provider: pickedProvider.id }); }}
            onInstall={() => send({ type: "install_cli", provider: pickedProvider.id })}
            install={chat.cliInstall}
          />
          {pickedUsable && <p className="text-xs text-mx-green" data-testid="connect-ok">✓ {pickedLabel} is connected. Next, pick its model.</p>}
        </>
      ) : (
        <div className="rounded-sm border border-mx-dim bg-mx-panel2 p-3" data-testid="wizard-local">
          <div className="font-semibold text-mx-bright">Open-weight models run through Ollama</div>
          {ollama.running && !(chat.ollamaInstall && !["done", "failed"].includes(chat.ollamaInstall.state))
            ? <FreeSetupChoice chat={chat} send={send} onAdvanced={() => go(S.model)} onDone={() => go(S.approvals)} />
            : <div className="mt-1"><OllamaSetup ollama={ollama} progress={chat.ollamaInstall} send={send} /></div>}
        </div>
      )}
    </div>
  );

  // ---- the planning model ------------------------------------------------------------------
  // The one LocalForge recommends for this computer comes first, on its own; the rest are folded away.
  const RECOMMENDED = "Recommended planner";
  const recInstalled = localOptions.find(o => o.roles?.includes(RECOMMENDED) && !o.problem);
  const recDownload = recInstalled ? undefined : ollama.suggested.find(m => m.roles.includes(RECOMMENDED) && !m.problem);
  const recommended = recInstalled ? recInstalled.id.replace(/^ollama(_chat)?\//, "") : recDownload?.name;
  const recPull = recDownload ? pullOf(chat.pulls, recDownload.name, "orchestrator") : undefined;
  const recActive = !!recInstalled && recInstalled.id === chat.model && planning;
  const recommendedCard = recommended ? (
    <div className="mt-1 rounded-sm border border-mx-bright bg-mx-dim/30 p-3" data-testid="recommended-planner">
      <div className="text-[10px] uppercase tracking-wide text-mx-muted">Recommended for this computer</div>
      <div className="mt-1 flex flex-wrap items-center gap-2">
        <span className="text-sm font-semibold text-mx-bright">{recommended}</span>
        <RoleTags roles={(recInstalled?.roles ?? recDownload?.roles ?? []).filter(r => r !== RECOMMENDED)} />
        <span className="flex-1" />
        {recActive ? (
          <span className="text-xs text-mx-green" data-testid="recommended-active">✓ Planning</span>
        ) : recInstalled ? (
          <button type="button" disabled={disabled} data-testid="use-recommended"
            onClick={() => { setBusy(`orch:${recInstalled.id}`); send({ type: "setup_choose_orchestrator", model: recInstalled.id }); }}
            className="rounded-sm border border-mx-mid px-3 py-1 text-xs text-mx-green hover:border-mx-bright hover:text-mx-bright disabled:opacity-50">Use it</button>
        ) : (
          <button type="button" disabled={disabled || isPulling(recPull)} data-testid="use-recommended"
            onClick={() => pull(recDownload!.name, { orchestrator: true }, "orchestrator")}
            className="rounded-sm border border-mx-mid px-3 py-1 text-xs text-mx-green hover:border-mx-bright hover:text-mx-bright disabled:opacity-50">
            {isPulling(recPull) ? "Downloading…" : `Download & use (${gb(recDownload!.diskGb)})`}
          </button>
        )}
      </div>
      <p className="mt-1 text-[11px] text-mx-muted">Fast enough to plan every step, and fits in memory beside the models that do the writing.</p>
      {recPull && <PullStatus pull={recPull} />}
    </div>
  ) : null;
  const cloudOpts = pickedProvider ? optionsFor(pickedProvider.id) : [];
  const stepModel = pickedProvider ? (
    <div className="space-y-3">
      {cloudOpts.length > 0 ? (
        <ProviderModels
          provider={pickedProvider.id}
          label={pickedProvider.label}
          options={cloudOpts}
          current={planning ? chat.model : ""}
          disabled={disabled}
          placeholder={modelPlaceholder[pickedProvider.id] ?? "model id"}
          onChoose={id => { setBusy(`orch:${id}`); send({ type: "setup_choose_orchestrator", model: id }); }}
          onTyped={id => { setBusy("orch:typed"); send({ type: "setup_choose_orchestrator", model: id, typed: true }); }}
        />
      ) : (
        <p className="text-sm text-mx-amber" data-testid="model-needs-connect">{pickedLabel} isn't connected yet. Go back one step to sign in or add a key.</p>
      )}
    </div>
  ) : (
    <div className="rounded-sm border border-mx-dim bg-mx-panel2 p-3" data-testid="wizard-local-models">
      {!ollama.running ? (
        <p className="text-sm text-mx-amber">Ollama isn't running yet. Go back one step to install or start it.</p>
      ) : (
        <>
            {recommendedCard}
            {recommended && (
              <button type="button" data-testid="show-other-planners" onClick={() => setShowOthers(v => !v)}
                className="mt-3 text-xs text-mx-green underline hover:text-mx-bright">
                {showOthers ? "Hide the other models" : `Choose a different model (${localOptions.length + ollama.suggested.length})`}
              </button>
            )}
            {(!recommended || showOthers) && (<>
            <p className="mt-2 text-xs text-mx-muted">
              Small models are often unreliable at planning; a paid model is the safer choice. A model that isn't recommended for this
              computer won't be downloaded; you'll be told why if you pick one.
            </p>
            {localOptions.length > 0 && (
              <div className="mt-2" data-testid="wizard-local-installed">
                <div className="mb-0.5 text-[10px] uppercase tracking-wide text-mx-muted">Already on this computer</div>
                {localOptions.map(o => (
                  <div key={o.id}>
                    <button
                      type="button"
                      disabled={disabled}
                      aria-pressed={o.id === chat.model}
                      onClick={() => {
                        if (o.problem) return setTried(o.id);  // say why, don't pretend it works
                        setTried(null);
                        setBusy(`orch:${o.id}`);
                        send({ type: "setup_choose_orchestrator", model: o.id });
                      }}
                      className={"flex w-full items-center gap-2 rounded-sm px-2 py-1 text-left text-xs hover:bg-mx-dim/40 " + (o.id === chat.model && planning ? "text-mx-green" : "text-mx-mid")}
                    >
                      <span aria-hidden>{o.id === chat.model && planning ? "●" : "○"}</span>
                      <span className="min-w-0 flex-1 truncate">{o.id.replace(/^ollama(_chat)?\//, "")}<RoleTags roles={o.roles} /></span>
                    </button>
                    {tried === o.id && o.problem && <p role="alert" className="px-2 pb-1 text-[11px] text-mx-red">Can't use it here: {o.problem}.</p>}
                    {!o.problem && <SpeedWarning text={o.warning} />}
                  </div>
                ))}
              </div>
            )}
            {ollama.suggested.length > 0 && (
              <div className="mt-3">
                <div className="mb-1 text-[10px] uppercase tracking-wide text-mx-muted">Download one</div>
                <ul className="space-y-2 text-xs">
                  {ollama.suggested.map(m => {
                    const p = pullOf(chat.pulls, m.name, "orchestrator");
                    return (
                      <li key={m.name} data-testid={`suggested-${m.name}`}>
                        <div className="flex items-center gap-2">
                          <span className="min-w-0 flex-1 truncate text-mx-mid">
                            {m.name} <span className="text-mx-muted">· {gb(m.diskGb)}</span><RoleTags roles={m.roles} />
                          </span>
                          <button
                            type="button"
                            disabled={disabled || isPulling(p)}
                            onClick={() => pull(m.name, { orchestrator: true }, "orchestrator")}
                            className="shrink-0 rounded-sm border border-mx-mid px-2 py-0.5 text-mx-green hover:border-mx-bright hover:text-mx-bright disabled:border-mx-dim disabled:text-mx-muted"
                          >
                            {isPulling(p) ? "Downloading…" : "Download & use"}
                          </button>
                        </div>
                        {!m.problem && <SpeedWarning text={m.warning} />}
                        <PullStatus pull={p} />
                      </li>
                    );
                  })}
                </ul>
              </div>
            )}
            <div className="mt-3">
              <TypedModel
                placeholder="Or type a model name, e.g. llama3.1:8b"
                label="Open-weight model name"
                buttonLabel="Download & use"
                disabled={disabled}
                onSubmit={name => pull(name, { orchestrator: true }, "orchestrator")}
                pulls={chat.pulls}
                ctx="orchestrator"
              />
            </div>
            </>)}
        </>
      )}
    </div>
  );

  // ---- step 2: the writers --------------------------------------------------------
  const rowDescription = (modality: string): React.ReactNode => {
    const t = targets[modality];
    if (!t) return null;
    return <span className={modality === "video" || (modality === "image" && t.target === "auto") ? "text-mx-muted italic" : "text-mx-bright"}>{t.description}</span>;
  };

  const stepWritersMode = (
    <div className="space-y-4">
      <p className="text-sm text-mx-mid">
        Each kind of work goes to its own model. Let localforge pick the best open-weight model that fits this computer, or choose them yourself.
      </p>
      <div className="flex flex-col gap-2 text-xs sm:flex-row" role="group" aria-label="Model mode">
        <button type="button" aria-pressed={!advanced} onClick={() => chooseMode("auto")} data-testid="mode-auto"
          className={"flex-1 rounded-sm border px-3 py-3 text-left " + (!advanced ? "border-mx-bright " : "border-mx-dim ") +  + (!advanced ? "bg-mx-dim/60 text-mx-bright" : "text-mx-mid hover:text-mx-bright")}>
          <span className="block font-semibold">Automatic</span>
          <span className="text-mx-muted">localforge picks, and downloads what's missing</span>
        </button>
        <button type="button" aria-pressed={advanced} onClick={() => chooseMode("advanced")} data-testid="mode-advanced"
          className={"flex-1 rounded-sm border px-3 py-3 text-left " + (advanced ? "border-mx-bright " : "border-mx-dim ") +  + (advanced ? "bg-mx-dim/60 text-mx-bright" : "text-mx-mid hover:text-mx-bright")}>
          <span className="block font-semibold">Advanced</span>
          <span className="text-mx-muted">choose any model for each kind of work</span>
        </button>
      </div>

      {confirmReset && (
        <div role="alert" data-testid="confirm-reset" className="rounded-sm border border-mx-amber p-3 text-xs text-mx-amber">
          Automatic would reset {pinned.length} model{pinned.length === 1 ? "" : "s"} you chose ({pinned.map(([, l]) => l).join(", ")}) to localforge's own picks.
          To change just one, use its Change button instead.
          <div className="mt-2 flex gap-2">
            <button type="button" data-testid="confirm-reset-yes" onClick={resetAll} className="rounded-sm border border-mx-amber px-2 py-0.5 hover:text-mx-bright">Reset them all</button>
            <button type="button" onClick={() => setConfirmReset(false)} className="rounded-sm border border-mx-dim px-2 py-0.5 text-mx-mid hover:text-mx-bright">Keep my choices</button>
          </div>
        </div>
      )}

      <p className="text-[11px] text-mx-muted">Automatic is right for most projects. You can change a single model later without touching the others.</p>
    </div>
  );

  // Automatic: one short plan. Which model does which job (one model often does them all), what is
  // already here, and one button that downloads whatever is missing.
  const autoRows = TASKS.filter(([m]) => ["coding", "docs", "general"].includes(m) && targets[m]?.autoModel && targets[m].target === "auto");
  const byModel = new Map<string, { jobs: string[]; installed: boolean; diskGb: number }>();
  for (const [m, label] of autoRows) {
    const t = targets[m];
    const row = byModel.get(t.autoModel!) ?? { jobs: [], installed: !!t.installed, diskGb: t.diskGb ?? 0 };
    row.jobs.push(label);
    byModel.set(t.autoModel!, row);
  }
  const missing = [...byModel.entries()].filter(([, r]) => !r.installed);
  const missingGb = missing.reduce((n, [, r]) => n + r.diskGb, 0);
  const autoRun = chat.autoSetup;
  const autoBusy = !!autoRun && (autoRun.state === "choosing" || autoRun.state === "downloading");
  const autoPlan = (
    <div className="space-y-3" data-testid="auto-plan">
      <div className="rounded-sm border border-mx-dim bg-mx-panel2 p-3">
        {[...byModel.entries()].map(([name, r]) => {
          const p = pullOf(chat.pulls, name, "auto-setup");
          return (
            <div key={name} className="py-1" data-testid={`auto-plan-${name}`}>
              <div className="flex flex-wrap items-center gap-2">
                <span className="text-sm font-semibold text-mx-bright">{name}</span>
                <span className={"text-[11px] " + (r.installed ? "text-mx-green" : "text-mx-amber")}>{r.installed ? "✓ on this computer" : `⬇ ${gb(r.diskGb)} to download`}</span>
              </div>
              <div className="text-xs text-mx-mid">{r.jobs.length === autoRows.length && r.jobs.length > 1 ? "Does all the writing: " : ""}{r.jobs.join(" · ")}</div>
              {p && <PullStatus pull={p} />}
            </div>
          );
        })}
        {byModel.size === 0 && <p className="text-xs text-mx-muted">Looking for the right models…</p>}
      </div>
      {missing.length > 0 ? (
        <div className="flex flex-wrap items-center gap-2">
          <button type="button" data-testid="auto-download" disabled={disabled || autoBusy || !setup.ollama.running}
            onClick={() => send({ type: "auto_free_setup", keep_planner: true })}
            className="rounded-sm border border-mx-bright px-3 py-1 text-xs text-mx-bright hover:bg-mx-dim/40 disabled:opacity-50">
            {autoBusy ? "Downloading…" : `Download ${gb(missingGb)} and use ${missing.length === 1 ? "it" : "them"}`}
          </button>
          <span className="text-[11px] text-mx-muted">until then, models already on this computer do the work</span>
        </div>
      ) : byModel.size > 0 ? (
        <p className="text-xs text-mx-green" data-testid="auto-ready">✓ Everything is on this computer. Nothing to download.</p>
      ) : null}
      {autoRun && autoRun.message && <p className={"text-xs " + (autoRun.state === "failed" ? "text-mx-red" : "text-mx-mid")}>{autoRun.message}</p>}
    </div>
  );

  const stepWriters = !advanced ? (
    <div className="space-y-3">
      <p className="text-sm text-mx-mid">LocalForge picked these for this computer. One model does every job it's good at, so less memory and fewer downloads.</p>
      {autoPlan}
    </div>
  ) : (
    <div className="space-y-3">
      <p className="text-sm text-mx-mid">
        {advanced ? "Use Change on a row to pick its model. Rows you leave alone stay automatic." : "These are LocalForge's picks for this computer. Anything missing downloads the first time it's needed, or now."}
      </p>
      <div className="space-y-2">
        {TASKS.filter(([m]) => targets[m] && m !== "video" && (advanced || m !== "image")).map(([modality, label, blurb]) => {
          const t = targets[modality];
          const autoPull = t.autoModel ? pullOf(chat.pulls, t.autoModel, "auto") : undefined;
          return (
            <Fragment key={modality}>
            <div className="rounded-sm border border-mx-dim bg-mx-panel2 p-3" data-testid={`task-${modality}`}>
              <div className="flex items-center justify-between gap-2">
                <div>
                  <div className="font-semibold text-mx-bright">{label}</div>
                  <div className="text-[11px] text-mx-muted">{blurb}</div>
                </div>
                {advanced && modality !== "video" && (
                  <button type="button" disabled={!connected} aria-expanded={open === modality} onClick={() => toggleRow(modality)}
                    className="shrink-0 rounded-sm border border-mx-dim px-2 py-0.5 text-xs text-mx-mid hover:border-mx-mid hover:text-mx-bright disabled:opacity-50">
                    {open === modality ? "Done" : "Change"}
                  </button>
                )}
              </div>
              <div className="mt-1 break-words text-xs">{rowDescription(modality)}</div>

              {!advanced && t.autoModel && t.installed === false && (
                <div className="mt-2">
                  <button type="button" disabled={disabled || isPulling(autoPull)} onClick={() => pull(t.autoModel!, undefined, "auto")}
                    className="rounded-sm border border-mx-mid px-2 py-0.5 text-xs text-mx-green hover:border-mx-bright hover:text-mx-bright disabled:border-mx-dim disabled:text-mx-muted">
                    {isPulling(autoPull) ? "Downloading…" : `Download now (${gb(t.diskGb)})`}
                  </button>
                  <span className="ml-2 text-[11px] text-mx-muted">or it asks the first time it's needed</span>
                  <PullStatus pull={autoPull} />
                </div>
              )}

              {modality === "image" && t.target.startsWith("api:") && (() => {
                const row: BudgetRow | undefined = chat.budgets.find(b => b.provider === t.target.split(":")[1]);
                return row ? <BudgetLine row={row} send={send} /> : null;
              })()}

              {advanced && open === modality && (
                <TaskChoices
                  modality={modality}
                  options={chat.delegateOptions[modality]}
                  pulls={chat.pulls}
                  disabled={disabled}
                  onPick={target => { send({ type: "set_delegate_target", modality, target, inline: true }); }}
                  onPull={(name) => pull(name, { modality }, modality)}
                  onNeedKey={() => go(S.source)}
                />
              )}
            </div>
            {modality === "general" && advanced && (
              <div className="rounded-sm border border-mx-dim bg-mx-panel2 p-3" data-testid="task-decision">
                <div className="mb-1 text-[11px] text-mx-muted">A small, fast model (“System 1”, like TypeSafe's Jev) that makes the pass/fail call on delegated work. Not for writing.</div>
                <DecisionRow
                  decision={chat.decision}
                  localModels={(setup?.ollama.models ?? []).map(m => m.name)}
                  pulls={chat.pulls}
                  connected={connected}
                  onDecision={(action, model) => send(action === "set" ? { type: "set_decision_model", model } : { type: "pull_model", model, ctx: "decision", use_as: { decision: true } })}
                />
              </div>
            )}
            </Fragment>
          );
        })}
      </div>
    </div>
  );

  // ---- step 3: review ----------------------------------------------------------------
  const fix = (which: "planner" | "writers") => { setOpen(null); setDismissedN(result?.n ?? 0); setStep(which === "planner" ? S.source : S.writers); };
  const stepApprovals = (
    <div className="space-y-4">
      <section aria-label="Approvals" className="rounded-sm border border-mx-dim bg-mx-panel2 p-3" data-testid="approval-choice">
                <div role="radiogroup" aria-label="Approval mode" className="grid gap-2 sm:grid-cols-2">
          {([
            ["manual", "Ask me each time", "You see every file change and command first and say yes or no. Safest while you get to know it."],
            ["auto", "Auto-approve", "Files are written and commands run without asking. Deleting files still asks. Fastest."],
          ] as const).map(([value, title, blurb]) => (
            <button
              key={value}
              type="button"
              role="radio"
              aria-checked={approval === value}
              data-testid={`approval-${value}`}
              onClick={() => chooseApproval(value)}
              className={"rounded-sm border p-2 text-left " + (approval === value ? "border-mx-bright bg-mx-dim/30" : "border-mx-dim hover:border-mx-mid")}
            >
              <div className={approval === value ? "font-semibold text-mx-bright" : "font-semibold text-mx-green"}>{approval === value ? "● " : "○ "}{title}</div>
              <div className="mt-0.5 text-[11px] text-mx-muted">{blurb}</div>
            </button>
          ))}
        </div>
        <p className="mt-2 text-[11px] text-mx-muted">Either way you approve a plan before anything is built. Change this any time with the Auto-approve box at the top.</p>
      </section>
    </div>
  );

  const stepReview = (
    <div className="space-y-4">
      <p className="text-sm text-mx-mid">This is what {mode === "edit" ? "this project uses" : "will be saved for this project"}. You can change it any time with Change models in the left panel.</p>
      <dl className="space-y-2 rounded-sm border border-mx-dim bg-mx-panel2 p-3 text-xs" data-testid="wizard-review">
        <div>
          <dt className="text-mx-mid">Plans and checks the work</dt>
          <dd className="text-mx-bright">{needsOrchestrator ? "nothing chosen yet" : chat.model}</dd>
        </div>
        {TASKS.filter(([m]) => targets[m] && m !== "video" && (m !== "image" || targets[m].target !== "auto")).map(([m, label]) => (
          <Fragment key={m}>
            <div>
              <dt className="text-mx-mid">{label}</dt>
              <dd className="break-words">{rowDescription(m)}</dd>
            </div>
            {m === "general" && (
              <div>
                <dt className="text-mx-mid">Decision (System 1)</dt>
                <dd className="break-words">{chat.decision.model === "auto" ? "automatic (a dedicated judge if installed, else another local model)" : chat.decision.model}</dd>
              </div>
            )}
          </Fragment>
        ))}
      </dl>
      <section aria-label="Setup check" className="rounded-sm border border-mx-dim bg-mx-panel2 p-3" data-testid="wizard-checks">
        <div className="mb-2 flex items-center justify-between">
          <h2 className="text-[11px] uppercase tracking-wide text-mx-mid">Does it all work?</h2>
          <button type="button" onClick={() => send({ type: "setup_checks_request" })} className="text-[11px] text-mx-green underline hover:text-mx-bright" data-testid="recheck">Check again</button>
        </div>
        <ChecksList checks={chat.setupChecks} onFix={fix} ollamaSlot={<OllamaSetup ollama={setup.ollama} progress={chat.ollamaInstall} send={send} compact />} />
      </section>
      <p className="text-xs text-mx-muted">Before anything is built you'll see a plan and approve it, even with Auto-approve on.</p>
      {anyPull && <p className="text-xs text-mx-amber">A download is still running. You can start now; it carries on in the background.</p>}
    </div>
  );

  const steps = [stepReady, stepSource, stepConnect, stepModel, stepWritersMode, stepWriters, stepApprovals, stepReview];
  const go = (next: number) => { setOpen(null); setDismissedN(result?.n ?? 0); setStep(next); };
  // What stops Next, said beside it.
  const blocker =
    step === S.source && !pickedId ? "Choose your paid model to continue" :
    step === S.connect && !pickedUsable ? (pickedId === "local" ? "Install or start Ollama to continue" : "Sign in or add a key to continue") :
    step === S.model && needsOrchestrator ? "Choose a planning model to continue" :
    step === S.approvals && approval === null ? "Choose how changes are approved" : null;
  const nextLabel: { [k: number]: string } = {
    [S.ready]: ollama.running ? "Next: the planner →" : "Skip for now →",
    [S.source]: pickedId ? `Next: connect ${pickedLabel} →` : "Next: connect it →",
    [S.connect]: "Next: pick the model →",
    [S.model]: "Next: the writers →",
    [S.writersMode]: "Next: see the models →",
    [S.writers]: "Next: approvals →",
    [S.approvals]: "Next: check and start →",
  };

  return (
    <CancelPull.Provider value={name => send({ type: "cancel_pull", model: name })}>
    <div className="mx-auto flex h-full max-w-5xl flex-col gap-4 overflow-y-auto px-6 pb-0 pt-0" data-testid="model-wizard">
      <div className="sticky top-0 z-10 bg-mx-bg pb-2 pt-6">
        <div className="flex items-start justify-between gap-3">
          <div>
            <h1 className="text-lg font-semibold uppercase tracking-widest text-mx-bright glow">{mode === "edit" ? "Change models" : "Set up LocalForge"}</h1>
            <div className="mt-2 w-[min(32rem,70vw)] lg:hidden">{stepper}</div>
          </div>
          <button type="button" onClick={onClose} aria-label="Close" title="Close" data-testid="wizard-x"
            className="shrink-0 rounded-sm border border-mx-dim px-2 text-mx-mid hover:border-mx-mid hover:text-mx-bright">✕</button>
        </div>
        {result && result.n > dismissedN && (
          <p role={result.ok ? "status" : "alert"} data-testid="setup-result"
            className={"mt-2 whitespace-pre-wrap rounded-sm border px-3 py-2 text-sm " + (!result.ok ? "border-mx-red text-mx-red" : result.warning ? "border-mx-amber text-mx-amber" : "border-mx-green text-mx-green")}>
            {result.message}
          </p>
        )}
      </div>

      <div className="flex min-h-0 gap-8">
      <aside className="hidden w-60 shrink-0 lg:block" aria-label="Setup steps" data-testid="wizard-steps">
        <ol className="space-y-3">
          {PHASES.map((phase, pi) => (
            <li key={phase}>
              <div className={"text-[10px] uppercase tracking-wide " + (STEPS[step].phase === pi ? "text-mx-bright" : "text-mx-muted")}>{phase}</div>
              <ol className="mt-1 space-y-0.5 border-l border-mx-dim pl-3">
                {STEPS.map((st, i) => st.phase !== pi ? null : (
                  <li key={st.title}>
                    <button type="button" disabled={i > maxStep} onClick={() => go(i)} aria-current={i === step ? "step" : undefined} data-testid={`wizard-step-${i}`}
                      className={"w-full text-left text-xs " + (i === step ? "text-mx-bright" : i < step ? "text-mx-green hover:text-mx-bright" : i <= maxStep ? "text-mx-mid hover:text-mx-bright" : "text-mx-muted")}>
                      <span aria-hidden className="inline-block w-4">{i < step ? "✓" : i === step ? "●" : "○"}</span>{st.title}
                    </button>
                  </li>
                ))}
              </ol>
            </li>
          ))}
        </ol>
        <p className="mt-6 border-t border-mx-dim pt-3 text-[11px] leading-relaxed text-mx-muted" data-testid="wizard-why">
          {step === S.connect && pickedId === "local" ? WHY_FREE : WHY[step]}
        </p>
      </aside>
      <div className="flex min-w-0 flex-1 flex-col gap-4">
      <div className="-mb-2">
        <div className="text-[11px] text-mx-muted" data-testid="wizard-count">Step {step + 1} of {STEPS.length} · {STEPS[step].title}</div>
        <h2 className="text-base text-mx-bright" data-testid="wizard-headline">{step === S.connect && pickedId === "local" ? "Set up the free models" : STEPS[step].headline}</h2>
      </div>
      {(step === S.writersMode || step === S.writers) && !setup.ollama.running && (
        <div className="rounded-sm border border-mx-amber/60 bg-mx-panel2 p-2" data-testid="writers-ollama">
          <div className="mb-1 text-xs text-mx-amber">The free writers need Ollama running on this computer.</div>
          <OllamaSetup ollama={setup.ollama} progress={chat.ollamaInstall} send={send} compact />
        </div>
      )}
      {steps[step]}

      {step === S.model && needsOrchestrator && setup.orchestrator.reason && (
        <p className="text-xs text-mx-amber" data-testid="setup-reason">Right now: {setup.orchestrator.reason}.</p>
      )}

      <div className="sticky bottom-0 z-10 flex items-center justify-between gap-2 border-t border-mx-dim bg-mx-bg py-3">
        <button type="button" onClick={onClose} className="rounded-sm border border-mx-dim px-3 py-1 text-xs text-mx-mid hover:border-mx-mid hover:text-mx-bright">
          {mode === "edit" ? "Close" : "Skip for now"}
        </button>
        <div className="flex items-center gap-2">
          {blocker && <span className={"text-[11px] " + (step === S.approvals ? "text-mx-amber" : "text-mx-muted")} data-testid={step === S.approvals ? "approval-hint" : "next-hint"}>{blocker}</span>}
          {step > 0 && (
            <button type="button" onClick={() => go(step - 1)} className="rounded-sm border border-mx-dim px-3 py-1.5 text-xs text-mx-mid hover:border-mx-mid hover:text-mx-bright">← Back</button>
          )}
          {step < S.review ? (
            <Primary testId="wizard-next" disabled={!!blocker} onClick={() => go(step + 1)}>
              {nextLabel[step]}
            </Primary>
          ) : (
            <Primary testId="wizard-finish" disabled={approval === null} onClick={onFinish}>
              {mode === "edit" ? "Save" : chat.setupChecks && !chat.setupChecks.ok ? "Start anyway" : "Start building"}
            </Primary>
          )}
        </div>
      </div>
      </div>
      </div>
    </div>
    </CancelPull.Provider>
  );
}

// No paid model: let LocalForge pick and download everything, or choose each model yourself.
function FreeSetupChoice({ chat, send, onAdvanced, onDone }: { chat: ChatState; send: (obj: object) => void; onAdvanced: () => void; onDone: () => void }) {
  const run = chat.autoSetup;
  const [started, setStarted] = useState(false);
  const working = started && run && (run.state === "choosing" || run.state === "downloading");
  useEffect(() => { if (started && run?.state === "done") onDone(); }, [run?.state]);  // eslint-disable-line react-hooks/exhaustive-deps
  if (started && run) {
    return (
      <div className="mt-2 text-xs" data-testid="free-setup-progress" aria-live="polite">
        <div className={run.state === "failed" ? "text-mx-red" : run.state === "done" ? "text-mx-green" : "text-mx-bright"}>
          {working ? "Setting up the free models… " : ""}{run.message}
        </div>
        {run.downloads.map(name => (
          <div key={name} className="mt-1.5">
            <div className="text-mx-mid">{name}</div>
            <PullStatus pull={pullOf(chat.pulls, name, "auto-setup")} />
          </div>
        ))}
        {run.state === "failed" && (
          <div className="mt-2 flex gap-2">
            <button type="button" onClick={() => send({ type: "auto_free_setup" })} className="rounded-sm border border-mx-green px-2 py-0.5 text-mx-green hover:text-mx-bright">Try again</button>
            <button type="button" onClick={onAdvanced} className="rounded-sm border border-mx-dim px-2 py-0.5 text-mx-mid hover:text-mx-bright">Pick them myself</button>
          </div>
        )}
      </div>
    );
  }
  return (
    <div className="mt-2 space-y-2" data-testid="free-setup-choice">
      <p className="text-xs text-mx-green">✓ Ollama is running.</p>
      <div className="grid gap-2 sm:grid-cols-2">
        <button type="button" data-testid="free-auto" disabled={!chat.connected}
          onClick={() => { setStarted(true); send({ type: "auto_free_setup" }); }}
          className="rounded-sm border border-mx-bright bg-mx-dim/30 p-3 text-left hover:border-mx-green">
          <span className="block font-semibold text-mx-bright">Set it all up for me</span>
          <span className="mt-0.5 block text-[11px] text-mx-muted">LocalForge picks the best free planner and writers that run well on this computer, downloads them, and sets everything up. Recommended.</span>
        </button>
        <button type="button" data-testid="free-advanced" onClick={onAdvanced}
          className="rounded-sm border border-mx-dim p-3 text-left hover:border-mx-mid">
          <span className="block font-semibold text-mx-green">Advanced: I'll pick</span>
          <span className="mt-0.5 block text-[11px] text-mx-muted">Choose the planning model, then each writer, yourself.</span>
        </button>
      </div>
    </div>
  );
}

// The choices for one task type: Auto, a local model (installed ones are used as they
// are, the rest downloaded first if they fit this computer), a paid model, or a name
// typed in.
function TaskChoices({
  modality,
  options,
  pulls,
  disabled,
  onPick,
  onPull,
  onNeedKey,
}: {
  modality: string;
  options: DelegateOptions | undefined;
  pulls: ChatState["pulls"];
  disabled: boolean;
  onPick: (target: string) => void;
  onPull: (name: string) => void;
  onNeedKey: () => void;
}) {
  const [tried, setTried] = useState<string | null>(null);  // an installed model that was picked but can't run here
  if (!options) return <div className="mt-2 text-xs italic text-mx-muted">Loading options…</div>;
  const isImage = modality === "image";
  const row = "block w-full rounded-sm px-2 py-1 text-left text-xs ";
  return (
    <div className="mt-2 space-y-2 border-t border-mx-dim pt-2" data-testid={`choices-${modality}`}>
      <button type="button" disabled={disabled} onClick={() => onPick("auto")}
        className={row + "hover:bg-mx-dim/40 " + (options.current === "auto" ? "text-mx-green" : "text-mx-mid")}>
        {isImage ? "Off (no image generation)" : "Automatic (best-fitting local model)"}
      </button>

      {isImage && options.cloud.length === 0 && (
        <p className="px-2 text-xs text-mx-muted">
          Image generation needs an OpenAI or Gemini API key.{" "}
          <button type="button" className="text-mx-green underline hover:text-mx-bright" onClick={onNeedKey}>Add one in step 1</button>.
        </p>
      )}

      {options.local.length > 0 && (
        <div>
          <div className="mb-0.5 px-2 text-[10px] uppercase tracking-wide text-mx-muted">Open-weight, on this computer (free)</div>
          {options.local.map(m => {
            const p = pullOf(pulls, m.name, modality);
            const current = options.current === `ollama:${m.name}`;
            return (
              <div key={m.name}>
                <div className="flex items-center gap-2">
                  <button type="button" disabled={disabled || !m.installed}
                    onClick={() => { if (m.problem) return setTried(m.name); setTried(null); onPick(m.name); }}
                    className={row + "min-w-0 flex-1 truncate " + (m.installed ? "hover:bg-mx-dim/40 " + (current ? "text-mx-green" : "text-mx-mid") : "cursor-default text-mx-muted")}>
                    {current ? "● " : ""}{m.name} <span className="text-mx-muted">· {m.installed ? "installed" : `${gb(m.disk_gb)} to download`}</span>{m.recommended && <RoleTags roles={["Recommended"]} />}
                  </button>
                  {!m.installed && (
                    <button type="button" disabled={disabled || isPulling(p)} onClick={() => onPull(m.name)}
                      className="shrink-0 rounded-sm border border-mx-mid px-2 py-0.5 text-xs text-mx-green hover:border-mx-bright hover:text-mx-bright disabled:border-mx-dim disabled:text-mx-muted">
                      {isPulling(p) ? "Downloading…" : "Download & use"}
                    </button>
                  )}
                </div>
                {tried === m.name && m.problem && <p role="alert" className="px-2 pb-1 text-[11px] text-mx-red">Can't use it here: {m.problem}.</p>}
                {!m.problem && <SpeedWarning text={m.warning} />}
                <PullStatus pull={p} />
              </div>
            );
          })}
        </div>
      )}

      {options.cloud.length > 0 && (
        <div>
          <div className="mb-0.5 px-2 text-[10px] uppercase tracking-wide text-mx-muted">{isImage ? "Image models (billed per image to your API key)" : "Paid (costs money)"}</div>
          {options.cloud.map(c => {
            const value = `${c.kind}:${c.provider}:${c.model}`;
            return (
              <button key={value} type="button" disabled={disabled} onClick={() => onPick(value)}
                className={row + "break-words hover:bg-mx-dim/40 " + (options.current === value ? "text-mx-amber" : "text-mx-mid")}>
                {c.provider} · {c.model.replace(/^gemini\//, "")} <span className="text-mx-muted">· {c.kind === "api" ? "API key" : "login"}</span>
                {typeof c.priceUsd === "number" && <span className="text-mx-muted"> · ~${c.priceUsd.toFixed(3)}/image</span>}
              </button>
            );
          })}
        </div>
      )}

      {!isImage && (
        <div className="px-2">
          <TypedModel
            placeholder="Type a model name, e.g. qwen2.5-coder:7b"
            label={`${modality} model name`}
            buttonLabel="Use"
            disabled={disabled}
            onSubmit={name => onPull(name)}
            pulls={pulls}
            ctx={modality}
          />
        </div>
      )}
    </div>
  );
}
