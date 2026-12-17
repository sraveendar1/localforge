// Mirrors StdioServer.handle_help_command()'s command list (src/wednesday/serve.py)
// so the chat input can suggest commands before the user hits Enter and finds
// out from the server. Keep in sync if a command is added there.
export const SLASH_COMMANDS: { name: string; description: string }[] = [
  { name: "/memory", description: "Show or clear this folder's memory" },
  { name: "/scratch", description: "List or clear this session's scratchpad" },
  { name: "/queue", description: "Show or clear the task queue" },
  { name: "/stop", description: "Stop the running task" },
  { name: "/clear", description: "Start a new session" },
  { name: "/usage", description: "Show token usage for the last task and this session" },
  { name: "/models", description: "Show the best-fit local model per task type, and what is installed" },
  { name: "/catalog", description: "Every open-weight model, grouped by what it's for, which can plan, which fit this machine" },
  { name: "/doctor", description: "Check everything's configured correctly" },
  { name: "/model", description: "Show or switch the orchestrator model" },
  { name: "/push", description: "Commit every change and push the current branch to GitHub (or just type “commit and push”)" },
  { name: "/pull", description: "Bring this branch up to date with GitHub (/pull merge combines both sides)" },
  { name: "/upgrade", description: "Check for better open-weight models that fit this machine (/upgrade now replaces them, /upgrade research searches the web)" },
  { name: "/budget", description: "Show or set a monthly limit for paid image generation" },
  { name: "/help", description: "Show this list of commands" },
  { name: "/compact", description: "Compact the conversation history" },
  { name: "/plan", description: "Propose a plan to approve before building (on|off)" },
  { name: "/branch", description: "Create a branch (or switch to one) and work on it" },
  { name: "/btw", description: "Ask your General model a side question while a task runs" },
  { name: "/godmode", description: "Skip every permission prompt for this session (on|off, dangerous)" },
  { name: "/mode", description: "General (a plain assistant) or Project (work on this folder)" },
  { name: "/listen", description: "Listen mode on|off: say “Wednesday” and what you want; short replies are read aloud" },
  { name: "/control", description: "Let Wednesday work this computer's apps (on|off; clicks and typing are always asked about)" },
];

export function matchSlashCommands(input: string): { name: string; description: string }[] {
  if (!input.startsWith("/") || input.includes(" ")) return [];
  const needle = input.toLowerCase();
  return SLASH_COMMANDS.filter(c => c.name.startsWith(needle));
}

export function SlashMenu({
  matches,
  activeIndex,
  onPick,
}: {
  matches: { name: string; description: string }[];
  activeIndex: number;
  onPick: (name: string) => void;
}) {
  if (matches.length === 0) return null;
  return (
    <div className="mx-3 mb-1 max-h-48 overflow-y-auto rounded-sm border border-mx-dim bg-mx-panel2 text-xs">
      {matches.map((c, i) => (
        <div
          key={c.name}
          className={"flex cursor-pointer items-center gap-2 px-2 py-1 " + (i === activeIndex ? "bg-mx-dim text-mx-bright" : "text-mx-mid hover:bg-mx-dim/50")}
          onMouseDown={e => { e.preventDefault(); onPick(c.name); }}
        >
          <span className="font-mono font-semibold text-mx-green">{c.name}</span>
          <span className="truncate text-mx-muted">{c.description}</span>
        </div>
      ))}
    </div>
  );
}
