import { useState } from "react";
import type { OllamaInstall, SetupStatus } from "./state";
import { Link } from "./SetupScreen";

// One click to get Ollama (which runs the free, open-weight models): install it when it's
// missing, or start it when it's installed but not running. Installing asks once, saying what is
// downloaded, from where, how big it is and where it goes; the backend then downloads Ollama's
// own release from GitHub, checks it against the release's published checksum, installs and
// starts it. No Homebrew or terminal is needed.

const STAGE: Record<OllamaInstall["state"], string> = {
  downloading: "Downloading Ollama…",
  verifying: "Checking the download against Ollama's published checksum…",
  installing: "Installing…",
  starting: "Starting Ollama…",
  done: "",
  failed: "",
};

const mb = (bytes: number) => `${Math.round(bytes / 1e6)} MB`;

export function OllamaSetup({ ollama, progress, send, compact }: {
  ollama: SetupStatus["ollama"]; progress: OllamaInstall | null; send: (obj: object) => void; compact?: boolean;
}) {
  const [confirming, setConfirming] = useState(false);
  const working = !!progress && progress.state !== "done" && progress.state !== "failed";
  if (ollama.running && !working) {
    return progress?.state === "done" && !compact ? <p className="text-xs text-mx-green" data-testid="ollama-done">✓ {progress.message}</p> : null;
  }
  const install = ollama.install;

  if (working) {
    const pct = progress!.total ? Math.min(100, Math.round((progress!.completed / progress!.total) * 100)) : 0;
    return (
      <div className="text-xs" data-testid="ollama-progress" aria-live="polite">
        <div className="text-mx-bright">{STAGE[progress!.state]}</div>
        {progress!.state === "downloading" && (
          <>
            <div className="mt-1 h-1.5 w-full overflow-hidden rounded-sm bg-mx-dim" role="progressbar" aria-valuenow={pct} aria-valuemin={0} aria-valuemax={100}>
              <div className="h-full bg-mx-green transition-[width]" style={{ width: `${pct}%` }} />
            </div>
            <div className="mt-0.5 text-mx-muted">{mb(progress!.completed)}{progress!.total ? ` of ${mb(progress!.total)} · ${pct}%` : ""}</div>
          </>
        )}
      </div>
    );
  }

  const failed = progress?.state === "failed" ? <p className="mt-1 text-xs text-mx-red" data-testid="ollama-failed">{progress.message}</p> : null;

  if (ollama.installed) {
    return (
      <div className="text-xs" data-testid="ollama-setup">
        <span className="text-mx-muted">Ollama is installed but not running. </span>
        <button type="button" data-testid="ollama-start" onClick={() => send({ type: "start_ollama" })} className="ml-1 rounded-sm border border-mx-mid px-2 py-0.5 text-mx-green hover:border-mx-bright hover:text-mx-bright">Start Ollama</button>
        {failed}
      </div>
    );
  }

  if (!install) {
    return (
      <p className="text-xs text-mx-muted" data-testid="ollama-setup">
        The free models run through <Link url="https://ollama.com/download">Ollama</Link>, which isn't installed. Install it, open it once, then come back.
      </p>
    );
  }

  return (
    <div className="text-xs" data-testid="ollama-setup">
      {!confirming ? (
        <>
          {!compact && <span className="text-mx-muted">The free models run through Ollama, which isn't installed yet. </span>}
          <button type="button" data-testid="ollama-install" onClick={() => setConfirming(true)} className="rounded-sm border border-mx-mid bg-mx-dim/20 px-2 py-0.5 font-semibold text-mx-green hover:border-mx-bright hover:text-mx-bright">
            {progress?.state === "failed" ? "Try installing Ollama again" : "Install Ollama"}
          </button>
        </>
      ) : (
        <div className="rounded-sm border border-mx-mid bg-mx-panel2 p-2" data-testid="ollama-confirm">
          <div className="text-mx-bright">Install Ollama on this computer?</div>
          <ul className="mt-1 list-disc space-y-0.5 pl-4 text-mx-muted">
            <li>Downloads <span className="font-mono">{install.file}</span> (about {install.sizeMb >= 1000 ? `${(install.sizeMb / 1000).toFixed(1)} GB` : `${install.sizeMb} MB`}) from Ollama's official release on GitHub.</li>
            <li>Checks it against the checksum Ollama publishes; a mismatch is thrown away.</li>
            <li>Installs it in {install.where} and starts it. No Homebrew or terminal needed.</li>
          </ul>
          <div className="mt-1.5 flex gap-2">
            <button type="button" data-testid="ollama-confirm-yes" onClick={() => { setConfirming(false); send({ type: "install_ollama" }); }} className="rounded-sm border border-mx-green px-2 py-0.5 font-semibold text-mx-green hover:text-mx-bright">Install</button>
            <button type="button" onClick={() => setConfirming(false)} className="rounded-sm border border-mx-dim px-2 py-0.5 text-mx-muted hover:text-mx-bright">Cancel</button>
          </div>
        </div>
      )}
      {failed}
    </div>
  );
}
