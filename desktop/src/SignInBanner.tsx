// One obvious way back in when a provider login has lapsed: a single button that opens the browser.
export function SignInBanner({ provider, busy, message, onSignIn, onHelp, compact }: {
  provider: string; busy: boolean; message?: string; onSignIn: () => void; onHelp?: () => void; compact?: boolean;
}) {
  if (!provider) return null;
  const name = provider.charAt(0).toUpperCase() + provider.slice(1);
  return (
    <div role="alert" data-testid="signin-banner" className={"rounded-sm border border-mx-amber bg-mx-panel2 " + (compact ? "mb-2 p-2 text-[11px]" : "mx-3 mt-2 p-3 text-sm")}>
      <div className="font-semibold text-mx-amber">Your {name} sign-in has expired</div>
      <div className="mt-0.5 text-mx-mid">{busy ? "Finish signing in in the browser window that just opened…" : "Sign in again to carry on. Your project and settings are untouched."}</div>
      <button type="button" data-testid="signin-button" disabled={busy} onClick={onSignIn}
        className="mt-2 w-full rounded-sm border border-mx-green bg-mx-panel2 px-2 py-1 text-mx-green hover:text-mx-bright disabled:opacity-60">
        {busy ? "Waiting for the browser…" : `Sign in to ${name} again`}
      </button>
      {onHelp && <button type="button" data-testid="signin-help" onClick={onHelp} className="mt-1 text-mx-muted underline hover:text-mx-bright">Still stuck? Walk me through it</button>}
      {message && !busy && <div className="mt-1 text-mx-red">{message}</div>}
    </div>
  );
}
