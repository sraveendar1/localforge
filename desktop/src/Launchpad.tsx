import { useEffect, useRef, useState } from "react";

// What the window shows when no project is open: on the very first launch a short intro to what
// Wednesday is and how it works; after that a launchpad (continue with the last project, recent
// projects, open a folder). A returning user can skip it altogether: the last project then opens by
// itself at launch. All of this is per-machine convenience, kept in localStorage.

const INTRO_SEEN = "wednesday.introSeen";
const SKIP_LAUNCHPAD = "wednesday.skipLaunchpad";

function read(key: string): boolean {
  try { return localStorage.getItem(key) === "1"; } catch { return false; }
}
function write(key: string, on: boolean): void {
  try { if (on) localStorage.setItem(key, "1"); else localStorage.removeItem(key); } catch { /* not remembered */ }
}
export const introSeen = () => read(INTRO_SEEN);
export const skipLaunchpad = () => read(SKIP_LAUNCHPAD);

const name = (path: string) => path.split(/[\\/]/).filter(Boolean).pop() ?? path;

const HOW: [string, string, string][] = [
  ["1", "A paid model plans", "Claude, OpenAI or Gemini (or a free model) reads your request and writes a plan you approve before anything is built."],
  ["2", "Free models do the work", "Open-weight models running on this computer write the code and docs, so the heavy lifting costs nothing."],
  ["3", "You stay in control", "Every change and command can ask you first. The planner checks the work, and your project's memory stays in the project."],
];

export function Launchpad({ recent, openElsewhere, onOpen, onOpenFolder, onChat }: {
  recent: string[]; openElsewhere: string[]; onOpen: (path: string) => void; onOpenFolder: () => void; onChat?: () => void;
}) {
  const [showIntro, setShowIntro] = useState(() => !introSeen());
  const [skip, setSkip] = useState(() => skipLaunchpad());
  const top = useRef<HTMLDivElement>(null);
  useEffect(() => { top.current?.scrollIntoView({ block: "start" }); }, [showIntro]);  // open at the top, not scrolled past the title
  const last = recent.find(f => !openElsewhere.includes(f.toLowerCase()));

  if (showIntro) {
    const done = () => { write(INTRO_SEEN, true); setShowIntro(false); };
    return (
      <div className="mx-auto flex min-h-full max-w-4xl flex-col justify-center gap-8 px-6 py-8" data-testid="intro" ref={top}>
        <div className="text-center">
          <h1 className="text-3xl font-semibold uppercase tracking-[0.3em] text-mx-bright glow">Wednesday</h1>
          <p className="mx-auto mt-4 max-w-2xl text-sm text-mx-mid">
            An AI coding assistant that keeps the heavy lifting on your own computer. A smart model plans; free models running here do the
            writing; you approve every plan.
          </p>
        </div>
        <ol className="grid gap-3 sm:grid-cols-3" aria-label="How it works">
          {HOW.map(([n, title, text]) => (
            <li key={n} className="rounded-sm border border-mx-dim bg-mx-panel2 p-4">
              <div className="flex h-7 w-7 items-center justify-center rounded-sm border border-mx-mid font-mono text-sm text-mx-green">{n}</div>
              <div className="mt-2 font-semibold text-mx-bright">{title}</div>
              <p className="mt-1 text-xs leading-relaxed text-mx-muted">{text}</p>
            </li>
          ))}
        </ol>
        <div className="rounded-sm border border-mx-dim bg-mx-panel2 p-4 text-xs text-mx-mid">
          <div className="font-semibold text-mx-bright">What happens next</div>
          <p className="mt-1">Pick a project folder. Wednesday asks whether you trust it, then a short guided setup chooses your models: sign in to a paid
            model (or go free), and it installs anything missing, like Ollama, for you.</p>
        </div>
        <div className="flex flex-wrap items-center justify-center gap-3">
          <button type="button" data-testid="intro-start" onClick={() => { done(); onOpenFolder(); }}
            className="rounded-sm border border-mx-green bg-mx-dim/30 px-5 py-2 text-sm font-semibold text-mx-green hover:text-mx-bright">
            Get started: open a project folder…
          </button>
          <button type="button" data-testid="intro-skip" onClick={done} className="text-xs text-mx-muted underline hover:text-mx-bright">
            Skip the intro
          </button>
        </div>
      </div>
    );
  }

  return (
    <div className="mx-auto flex min-h-full max-w-3xl flex-col justify-center gap-6 px-6 py-8" data-testid="launchpad" ref={top}>
      <div>
        <h1 className="text-lg font-semibold uppercase tracking-widest text-mx-bright glow">Welcome back</h1>
        <p className="mt-1 text-xs text-mx-muted">Pick up where you left off, or open another project.</p>
      </div>
      {last && (
        <button type="button" data-testid="launch-continue" onClick={() => onOpen(last)}
          className="flex items-center justify-between gap-3 rounded-sm border border-mx-bright bg-mx-dim/30 p-4 text-left hover:border-mx-green">
          <span className="min-w-0">
            <span className="block text-[11px] uppercase tracking-wide text-mx-muted">Continue</span>
            <span className="block truncate text-base font-semibold text-mx-bright">{name(last)}</span>
            <span className="block truncate font-mono text-[11px] text-mx-muted">{last}</span>
          </span>
          <span aria-hidden className="shrink-0 text-lg text-mx-green">→</span>
        </button>
      )}
      {recent.length > 1 && (
        <div>
          <div className="mb-1.5 text-[11px] uppercase tracking-wide text-mx-muted">Recent projects</div>
          <ul className="grid gap-2 sm:grid-cols-2" data-testid="launch-recent">
            {recent.filter(f => f !== last).slice(0, 8).map(f => {
              const elsewhere = openElsewhere.includes(f.toLowerCase());
              return (
                <li key={f}>
                  <button type="button" onClick={() => onOpen(f)} title={f}
                    className="w-full rounded-sm border border-mx-dim bg-mx-panel2 p-3 text-left hover:border-mx-mid">
                    <span className="block truncate text-sm text-mx-green">{name(f)}{elsewhere && <span className="ml-1 text-[10px] text-mx-muted">· open in another window</span>}</span>
                    <span className="block truncate font-mono text-[10px] text-mx-muted">{f}</span>
                  </button>
                </li>
              );
            })}
          </ul>
        </div>
      )}
      <div className="flex flex-wrap items-center gap-3">
        <button type="button" data-testid="launch-open" onClick={onOpenFolder}
          className="rounded-sm border border-mx-green px-4 py-2 text-sm font-semibold text-mx-green hover:text-mx-bright">
          Open a folder…
        </button>
        {onChat && (
          <button type="button" data-testid="launch-chat" onClick={onChat} title="A plain assistant, like a chat: ask anything, no project needed"
            className="rounded-sm border border-mx-mid px-4 py-2 text-sm font-semibold text-mx-mid hover:text-mx-bright">
            Start a chat
          </button>
        )}
        <button type="button" onClick={() => setShowIntro(true)} className="text-xs text-mx-muted underline hover:text-mx-bright" data-testid="launch-intro">
          What is Wednesday?
        </button>
      </div>
      <label className="flex items-center gap-2 text-xs text-mx-mid">
        <input type="checkbox" checked={skip} data-testid="launch-skip"
          onChange={e => { setSkip(e.target.checked); write(SKIP_LAUNCHPAD, e.target.checked); }} />
        Skip this screen next time: open my last project straight away
      </label>
    </div>
  );
}
