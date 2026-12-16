// "This computer": desktop control (Wednesday opening apps, looking at the front window, scrolling, and --
// each time you allow it -- clicking and typing there). Off until switched on here or with /control on.
// On a Mac it needs two permissions, each with a button that opens the right System Settings page.
import type { DesktopStatus } from "./state";

const PERMISSIONS: [string, string, string][] = [
  ["accessibility", "Accessibility", "to read buttons and fields, and to click and type when you allow it"],
  ["screen_recording", "Screen Recording", "for screenshots and the picture shown with each request"],
];

export function ThisComputerCard({ status, send }: { status: DesktopStatus | null; send: (o: object) => void }) {
  const btn = "rounded-sm border px-2 py-1 text-xs disabled:opacity-50 ";
  if (!status) return <section className="mt-3 rounded-sm border border-mx-dim bg-mx-panel2 p-3 text-xs text-mx-muted">Checking this computer…</section>;
  return (
    <section className="mt-3 rounded-sm border border-mx-dim bg-mx-panel2 p-3" data-testid="connector-computer">
      <div className="flex items-center gap-2">
        <span className="font-semibold text-mx-bright">This computer</span>
        <span className={"text-xs " + (status.enabled ? "text-mx-green" : "text-mx-muted")}>{status.enabled ? "desktop control on" : "off"}</span>
        {status.supported && (
          <button type="button" data-testid="computer-toggle" onClick={() => send({ type: "desktop_set", enabled: !status.enabled })}
            className={btn + "ml-auto " + (status.enabled ? "border-mx-dim text-mx-mid hover:text-mx-bright" : "border-mx-green text-mx-green hover:text-mx-bright")}>
            {status.enabled ? "Turn off" : "Turn on"}
          </button>
        )}
      </div>
      <p className="mt-0.5 text-xs text-mx-muted">
        Lets Wednesday open apps, look at the front window and scroll. Every click, typed text and shortcut is shown to you
        first (Allow once), even in GodMode; Stop, or moving the mouse, stops it.
      </p>
      {!status.supported ? (
        <p className="mt-2 text-xs text-mx-amber">{status.problem ?? "Desktop control works on macOS so far."}</p>
      ) : status.enabled && (
        <div className="mt-2 space-y-1.5">
          {PERMISSIONS.filter(([id]) => id in status.permissions).map(([id, label, why]) => (
            <div key={id} className="flex items-center gap-2 text-xs">
              <span className={status.permissions[id] ? "text-mx-green" : "text-mx-red"}>{status.permissions[id] ? "✓" : "✗"}</span>
              <span className="text-mx-bright">{label}</span>
              <span className="text-mx-muted">{why}</span>
              {!status.permissions[id] && (
                <button type="button" data-testid={`computer-allow-${id}`} onClick={() => send({ type: "desktop_permission", which: id })}
                  className={btn + "ml-auto border-mx-amber text-mx-amber hover:text-mx-bright"}>Allow…</button>
              )}
            </div>
          ))}
          {status.problem && <p className="text-xs text-mx-amber">{status.problem}</p>}
          <button type="button" onClick={() => send({ type: "desktop_status_request" })} className={btn + "border-mx-dim text-mx-mid hover:text-mx-bright"}>Check again</button>
        </div>
      )}
    </section>
  );
}
