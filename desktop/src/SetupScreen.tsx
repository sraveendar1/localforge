import { useEffect, useState } from "react";
import { openUrl } from "@tauri-apps/plugin-opener";
import type { OllamaInstall, SetupProvider, SetupResult, SetupStatus } from "./state";
import { OllamaSetup } from "./OllamaSetup";

async function openLink(url: string) {
  try {
    await openUrl(url);
  } catch {
    window.open(url, "_blank", "noreferrer");
  }
}

export function Link({ url, children }: { url: string; children: React.ReactNode }) {
  return (
    <button type="button" onClick={() => openLink(url)} className="text-mx-green underline hover:text-mx-bright">
      {children}
    </button>
  );
}

// The one-click install of each provider's own tool: what it's called and what installing it does.
const TOOL: Record<string, { name: string; how: string }> = {
  claude: { name: "Claude Code", how: "Runs Anthropic's own installer (claude.ai/install.sh). It puts the claude command in your home folder: no admin password, Node or Homebrew needed. Then the Claude sign-in opens in your browser." },
  codex: { name: "Codex", how: "Downloads Codex from OpenAI's release on GitHub (checked against GitHub's published checksum) into your home folder: no admin password or Node needed. Then the ChatGPT sign-in opens in your browser." },
  gemini: { name: "the Gemini CLI", how: "Installs Google's Gemini CLI with npm into your home folder (it needs Node.js 20 or newer; you'll be told if it's missing). Afterwards, run gemini once in Terminal to sign in with Google." },
};

export function ProviderCard({
  provider,
  busy,
  disabled,
  onKey,
  onLogin,
  onInstall,
  install,
}: {
  provider: SetupProvider;
  busy: string | null;
  disabled: boolean;
  onKey: (key: string) => void;
  onLogin: () => void;
  onInstall?: () => void;  // installs the provider's command (Claude Code) with its maker's own installer
  install?: { provider: string; state: "installing" | "done" | "failed"; line: string } | null;
}) {
  const [key, setKey] = useState("");
  const [confirmInstall, setConfirmInstall] = useState(false);
  const installing = install?.provider === provider.id && install.state === "installing";
  const tool = provider.cli ? TOOL[provider.cli.command] ?? { name: provider.cli.command, how: "Installs it into your home folder." } : null;
  const savingKey = busy === `key:${provider.id}`;
  const checkingLogin = busy === `login:${provider.id}`;
  return (
    <div className="rounded-sm border border-mx-dim bg-mx-panel2 p-3" data-testid={`setup-${provider.id}`}>
      <div className="flex items-center justify-between">
        <span className="font-semibold text-mx-bright">{provider.label}</span>
        {provider.keySet && <span className="text-xs text-mx-green">API key saved ✓</span>}
      </div>

      {provider.cli && (
        <div className="mt-2 text-xs">
          {provider.cli.installed ? (
            <button
              type="button"
              disabled={disabled}
              onClick={onLogin}
              className="rounded-sm border border-mx-mid px-3 py-1 text-mx-green hover:border-mx-bright hover:text-mx-bright disabled:opacity-50"
            >
              {checkingLogin ? "Checking your login…" : `Use my ${provider.cli.command} login`}
            </button>
          ) : (
            <span className="text-mx-muted">
              {({ claude: "To use your Claude subscription, LocalForge needs Claude Code (the claude command in Terminal). The Claude desktop app alone isn't enough.",
                 codex: "To use your ChatGPT subscription, LocalForge needs the Codex CLI (the codex command in Terminal).",
                 gemini: "To use your Google login, LocalForge needs the Gemini CLI (the gemini command in Terminal).",
               } as Record<string, string>)[provider.cli.command] ?? `To use your subscription, LocalForge needs the ${provider.cli.command} command, which isn't installed.`}{" "}
              {provider.cli.canInstall && onInstall ? "" : <><Link url={provider.cli.installHint}>How to install it</Link>. Then sign in from here. </>}Or paste an API key below instead.
              {provider.cli.canInstall && onInstall && (
                installing ? (
                  <span className="mt-1.5 block text-mx-bright" data-testid="cli-installing" aria-live="polite">Installing {tool!.name}… <span className="text-mx-muted">{install!.line}</span></span>
                ) : !confirmInstall ? (
                  <span className="mt-1.5 block">
                    <button type="button" data-testid="cli-install" disabled={disabled} onClick={() => setConfirmInstall(true)}
                      className="rounded-sm border border-mx-mid bg-mx-dim/20 px-3 py-1 font-semibold text-mx-green hover:border-mx-bright hover:text-mx-bright disabled:opacity-50">
                      {install?.provider === provider.id && install.state === "failed" ? `Try installing ${tool!.name} again` : `Install ${tool!.name}`}
                    </button>
                    {install?.provider === provider.id && install.state === "failed" && <span className="mt-1 block text-mx-red" data-testid="cli-install-failed">{install.line}</span>}
                  </span>
                ) : (
                  <span className="mt-1.5 block rounded-sm border border-mx-mid p-2" data-testid="cli-install-confirm">
                    <span className="block text-mx-bright">Install {tool!.name} on this computer?</span>
                    <span className="mt-0.5 block">{tool!.how}</span>
                    <span className="mt-1.5 flex gap-2">
                      <button type="button" data-testid="cli-install-yes" onClick={() => { setConfirmInstall(false); onInstall(); }} className="rounded-sm border border-mx-green px-2 py-0.5 font-semibold text-mx-green hover:text-mx-bright">{provider.cli.command === "gemini" ? "Install" : "Install and sign in"}</button>
                      <button type="button" onClick={() => setConfirmInstall(false)} className="rounded-sm border border-mx-dim px-2 py-0.5 text-mx-muted hover:text-mx-bright">Cancel</button>
                    </span>
                  </span>
                )
              )}
            </span>
          )}
          {provider.cli.installed && (
            <span className="ml-2 text-mx-muted">uses your subscription, no API key needed</span>
          )}
        </div>
      )}

      <form
        className="mt-2 flex items-center gap-2"
        onSubmit={e => {
          e.preventDefault();
          if (key.trim() && !disabled) {
            onKey(key);
            setKey("");
          }
        }}
      >
        <input
          type="password"
          value={key}
          onChange={e => setKey(e.target.value)}
          placeholder={provider.keySet ? "Replace the saved API key…" : "Paste an API key…"}
          aria-label={`${provider.label} API key`}
          autoComplete="off"
          spellCheck={false}
          disabled={disabled}
          className="min-w-0 flex-1 rounded-sm border border-mx-dim bg-mx-panel px-2 py-1 text-xs text-mx-mid disabled:opacity-50"
        />
        <button
          type="submit"
          disabled={disabled || !key.trim()}
          className="shrink-0 rounded-sm border border-mx-mid px-3 py-1 text-xs text-mx-green hover:border-mx-bright hover:text-mx-bright disabled:border-mx-dim disabled:text-mx-muted"
        >
          {savingKey ? "Checking…" : "Save key"}
        </button>
      </form>
      {provider.id === "gemini" && (
        <div className="mt-1 text-xs text-mx-muted" data-testid="gemini-credit-note">
          A Google AI Pro subscription doesn't make API calls free, but it includes $10 a month in Google Cloud credits that can pay for
          them once activated (<Link url="https://developers.google.com/program">how</Link>). Gemini image generation has no free tier; you can set a
          monthly limit in Models so it never goes past that.
        </div>
      )}
      {provider.keyUrl && (
        <div className="mt-1 text-xs text-mx-muted">
          No key yet? <Link url={provider.keyUrl}>Get one</Link>. It's checked with {provider.label.split(" ")[0]} and stored only on this computer.
        </div>
      )}
    </div>
  );
}

// First-run setup, so a new user never needs a terminal for `localforge setup`:
// one model plans and reviews the work (the orchestrator), either through a
// provider account (an API key, or the login of a CLI they already use) or a
// local model. Shown while no orchestrator can run; the coding/docs/general
// models are picked automatically and downloaded (asking first) when needed.
export function SetupScreen({
  status,
  result,
  connected,
  send,
  onSkip,
  skipLabel = "Skip for now",
  mode = "setup",
  ollamaInstall,
  cliInstall,
}: {
  status: SetupStatus;
  result: SetupResult | null;
  connected: boolean;
  send: (obj: object) => void;
  onSkip: () => void;
  skipLabel?: string;
  ollamaInstall?: OllamaInstall | null;
  cliInstall?: { provider: string; state: "installing" | "done" | "failed"; line: string } | null;
  // "setup": nothing works yet (first run). "manage": opened from Models to add or
  // replace a key or login while the current orchestrator keeps working.
  mode?: "setup" | "manage";
}) {
  const [busy, setBusy] = useState<string | null>(null);
  useEffect(() => { setBusy(null); }, [result?.n]);  // an answer arrived: whatever was in flight is done
  const anyBusy = busy !== null || !connected;
  const usable = status.ollama.models.filter(m => !m.problem);

  return (
    <div className="mx-auto flex h-full max-w-xl flex-col gap-4 overflow-y-auto px-6 py-8" data-testid="setup-screen">
      <div>
        <div className="flex items-start justify-between gap-3">
          <h1 className="text-lg font-semibold uppercase tracking-widest text-mx-bright glow">{mode === "manage" ? "Accounts & keys" : "Set up localforge"}</h1>
          <button type="button" onClick={onSkip} aria-label="Close" title="Close" data-testid="setup-x"
            className="shrink-0 rounded-sm border border-mx-dim px-2 text-mx-mid hover:border-mx-mid hover:text-mx-bright">✕</button>
        </div>
        {mode === "manage" ? (
          <p className="mt-2 text-sm text-mx-mid">
            Add or replace an API key, or sign in with a CLI login you already use. Keys are checked with the provider and stay on this
            computer. Your orchestrator ({status.orchestrator.model || "none"}) keeps working as it is; a new key only becomes a choice
            in Models, for example to send images to Gemini.
          </p>
        ) : (
          <p className="mt-2 text-sm text-mx-mid">
            localforge uses one model to plan and review your work. Choose how to sign in to it. The models that write the
            code run on this computer, are picked for you, and are downloaded (after asking you) the first time they're needed.
          </p>
        )}
        {mode === "setup" && status.orchestrator.reason && (
          <p className="mt-2 text-xs text-mx-amber" data-testid="setup-reason">Right now: {status.orchestrator.reason}.</p>
        )}
      </div>

      <div className="space-y-3">
        {status.providers.map(p => (
          <ProviderCard
            key={p.id}
            provider={p}
            busy={busy}
            disabled={anyBusy}
            onKey={key => { setBusy(`key:${p.id}`); send({ type: "save_api_key", provider: p.id, key }); }}
            onLogin={() => { setBusy(`login:${p.id}`); send({ type: "setup_use_login", provider: p.id }); }}
            onInstall={() => send({ type: "install_cli", provider: p.id })}
            install={cliInstall}
          />
        ))}
      </div>

      {mode === "setup" && (
      <div className="rounded-sm border border-mx-dim bg-mx-panel2 p-3" data-testid="setup-local">
        <div className="font-semibold text-mx-bright">Or run everything on this computer (free)</div>
        {!status.ollama.running ? (
          <div className="mt-1"><OllamaSetup ollama={status.ollama} progress={ollamaInstall ?? null} send={send} /></div>
        ) : usable.length === 0 && status.ollama.models.length === 0 ? (
          <p className="mt-1 text-xs text-mx-muted">
            Ollama is running but has no models yet. In a terminal, <span className="font-mono">ollama pull llama3.1:8b</span> gets a good small one, then come back.
          </p>
        ) : (
          <ul className="mt-2 space-y-1 text-xs">
            {status.ollama.models.map(m => (
              <li key={m.name}>
                <button
                  type="button"
                  disabled={anyBusy || !!m.problem}
                  title={m.problem ?? undefined}
                  onClick={() => { setBusy(`local:${m.name}`); send({ type: "setup_choose_orchestrator", model: `ollama/${m.name}` }); }}
                  className={"rounded-sm border px-3 py-1 " + (m.problem ? "cursor-not-allowed border-mx-dim text-mx-muted line-through" : "border-mx-mid text-mx-green hover:border-mx-bright hover:text-mx-bright") + " disabled:opacity-60"}
                >
                  Use {m.name}
                </button>
                {m.problem && <span className="ml-2 text-mx-red">Can't run here: {m.problem}.</span>}
              </li>
            ))}
            <li className="text-mx-muted">Small local models are often unreliable at planning; a paid model above is the safer choice.</li>
          </ul>
        )}
      </div>
      )}

      {result && (
        <p
          role={result.ok ? "status" : "alert"}
          data-testid="setup-result"
          className={"whitespace-pre-wrap rounded-sm border px-3 py-2 text-sm " + (result.ok ? "border-mx-green text-mx-green" : "border-mx-red text-mx-red")}
        >
          {result.message}
        </p>
      )}

      <div className="flex items-center justify-between text-xs text-mx-muted">
        <span>{mode === "manage" ? "Models (left panel) is where you choose which one does what." : "You can change all of this later in Models (left panel)."}</span>
        <button type="button" onClick={onSkip} className="rounded-sm border border-mx-dim px-3 py-1 text-mx-mid hover:border-mx-mid hover:text-mx-bright">
          {skipLabel}
        </button>
      </div>
    </div>
  );
}
