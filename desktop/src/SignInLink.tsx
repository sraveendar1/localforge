import { useState } from "react";
import { openLink } from "./RichText";
import type { ChatState } from "./state";

// While a web sign-in (e.g. `claude auth login`) is running: the page it wants opened, as a button,
// in case the browser didn't open by itself, and a box for the code the page shows if it asks for one.
export function SignInLink({ link, send }: { link: ChatState["signinLink"]; send: (obj: object) => void }) {
  const [code, setCode] = useState("");
  const [sent, setSent] = useState(false);
  if (!link) return null;
  const name = { anthropic: "Claude", openai: "OpenAI", gemini: "Gemini" }[link.provider] ?? link.provider;
  return (
    <div className="rounded-sm border border-mx-amber bg-mx-panel2 p-3 text-xs" data-testid="signin-link">
      <div className="font-semibold text-mx-amber">Signing in to {name}…</div>
      <p className="mt-1 text-mx-mid">Finish in your browser. If no browser page opened, open it here:</p>
      <button type="button" data-testid="signin-open" onClick={() => void openLink(link.url)}
        className="mt-1.5 rounded-sm border border-mx-green px-2 py-1 font-semibold text-mx-green hover:text-mx-bright">
        Open the sign-in page
      </button>
      <form className="mt-2 flex gap-2" onSubmit={e => { e.preventDefault(); if (code.trim()) { send({ type: "signin_code", code: code.trim() }); setSent(true); setCode(""); } }}>
        <input value={code} onChange={e => setCode(e.target.value)} data-testid="signin-code" aria-label="Sign-in code"
          placeholder={link.codePrompt ? "If the page shows a code, paste it here" : "Paste a code here only if the page shows one"}
          className="min-w-0 flex-1 rounded-sm border border-mx-dim bg-mx-bg px-2 py-1 text-mx-bright placeholder:text-mx-muted focus:border-mx-mid focus:outline-none" />
        <button type="submit" disabled={!code.trim()} className="rounded-sm border border-mx-mid px-2 py-1 text-mx-green hover:text-mx-bright disabled:opacity-50">Send code</button>
      </form>
      {sent && <p className="mt-1 text-mx-green">Code sent. Waiting for the sign-in to finish…</p>}
    </div>
  );
}
