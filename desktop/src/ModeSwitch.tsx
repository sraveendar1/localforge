// General / Project, like Claude's chat and Claude Code. General: a plain assistant (no plan step, project
// brief, checks or AGENTS.md). Project: the coding harness for the open folder. In a chat with no project
// (~/Wednesday), "Project" opens a folder instead.
export function ModeSwitch({ mode, chatFolder, disabled, onMode, onOpenProject }: {
  mode: "project" | "general"; chatFolder: boolean; disabled: boolean;
  onMode: (mode: "project" | "general") => void; onOpenProject: () => void;
}) {
  const item = (on: boolean) => "px-2 py-0.5 text-sm " + (on ? "bg-mx-green/20 text-mx-bright" : "text-mx-muted hover:text-mx-bright");
  return (
    <div className="flex shrink-0 overflow-hidden rounded-sm border border-mx-dim" role="group" aria-label="Mode" data-testid="mode-switch">
      <button type="button" className={item(mode === "general")} disabled={disabled} aria-pressed={mode === "general"} data-testid="mode-general"
        title="General: a plain assistant. Ask anything; no plans or project checks." onClick={() => mode !== "general" && onMode("general")}>
        General
      </button>
      <button type="button" className={item(mode === "project")} disabled={disabled && !chatFolder} aria-pressed={mode === "project"} data-testid="mode-project"
        title={chatFolder ? "Project: open a folder to work on code" : "Project: work on this folder, with a plan first and checks after"}
        onClick={() => (chatFolder ? onOpenProject() : mode !== "project" && onMode("project"))}>
        Project
      </button>
    </div>
  );
}
