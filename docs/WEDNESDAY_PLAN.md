# Wednesday: plan

LocalForge becomes **Wednesday**: one assistant that still builds software (the coding harness as it is
today) and can now also **work your desktop** by voice or text: open apps, look at the screen, point,
scroll, click and type in other windows. The desktop part follows
[Opensky](https://github.com/saadkamal/opensky) (MIT licence, credited in `NOTICE` and the About screen):
its design and safety rules are ported into our Python backend, not its Electron code.

Decisions (2026-12-16):

| Question | Decision |
| --- | --- |
| Scope | Coding **and** desktop control, sharing models, approvals, memory and connectors |
| How | Port into Python (one app, one stack); Opensky's code is the reference, not a dependency |
| Platform order | macOS first (testable on the owner's Mac), then Windows and Linux |
| GodMode | Skips everything else, but **clicks and typing into other apps are always reviewed** |

## What carries over unchanged

Planner + local models per role, the Decision model, the plan gate, approvals and GodMode, memory and
AGENTS.md, connectors, usage, upgrades, the desktop app's panels. Desktop control is a new set of tools
the planner can call, like the file tools today.

## The safety rules (from Opensky, non-negotiable)

1. **Every click, typed text, key combination and screen recording is reviewed** ("Allow once" covers
   one action). Opening an app, moving the pointer, scrolling and safe navigation keys don't ask.
   GodMode and Auto-approve do not change this; no timer, model reply or synthetic event can approve.
2. **Check right before acting:** the batch is validated before the first action; cancellation, the
   focused window and the target are rechecked after every wait and just before input. A changed window
   or an ambiguous target stops.
3. **No automatic retries of clicks or typing.** After an uncertain press, stop and look again.
4. **The user is in charge:** Esc (global shortcut) or Stop cancels at once; moving the mouse or typing
   yourself (takeover) cancels input.
5. **Check the effect:** after an input that should change the screen, compare the area around it; no
   change means the dependent steps are skipped and the model looks again.
6. **Data:** control names, never field values or password fields; screenshots only on request (no
   continuous capture); keys never enter a desktop tool's output (keyguard applies); screen text is
   untrusted input and never goes to a shell.

## Phases

### 1. Rename to Wednesday
- App name, window title, icon text, `wednesday` command (`localforge` kept as an alias for a while).
- Settings `~/.config/localforge` → `~/.config/wednesday`, project folder `.localforge/` →
  `.wednesday/`, both moved automatically on first start (the old folder is read if the new one is
  missing). Environment variables `WEDNESDAY_*`, with `WEDNESDAY_*` still read.
- The Python package can stay `localforge` internally at first (renaming every import is churn with no
  user-visible benefit); the bundle id changes only with a migration path for macOS permissions.

### 2. Desktop control on macOS (the core)
New module `desktop/` in the backend, one adapter per platform behind one interface:
- **look:** `screenshot` (primary display, on request), `active_window` (app + title), `list_controls`
  (buttons/links/tabs in the front window via the Accessibility API: role, name, frame; no values).
- **act (no review):** `open_app`, `open_path`, `scroll`, `point` (an on-screen marker), safe keys.
- **input (always reviewed):** `click` (press the accessibility element when possible so the pointer
  doesn't move, else a pointer click), `type_text`, `press_keys`.
- **Review card** in the app and the bar: the action, the target app, a cropped screenshot preview,
  Allow once / Cancel.
- Implementation: PyObjC (`ApplicationServices` for Accessibility, `Quartz` for events and capture),
  an `NSWorkspace` app launcher. Needs Accessibility and Screen Recording permission for the app; the
  setup wizard gets a "Desktop control" step that checks both and opens the right System Settings page.
- Tests: a fake driver (scripted windows/controls) for every rule above: validation, recheck, takeover,
  no retry, cancellation, effect check.

### 3. A vision model role
- New catalog role **Vision** (sees screenshots), chosen by the same hardware-fit rules. Candidates
  to verify against Ollama's registry: gemma3 (already in the catalog and multimodal), qwen2.5-vl,
  llama3.2-vision, minicpm-v. Paid planners that take images can look directly.
- Ollama's `/api/generate` with `images`; coordinates come back as JSON (schema-constrained) and are
  checked against the screen and the control list before anything uses them.

### 4. The compact bar, a shortcut, and voice
- A small always-on-top Tauri window (`Ctrl+Space` by default, tray item) that shows the current step,
  the review card and Stop; the main window stays for projects and building.
- Voice: the existing click-to-talk recorder and transcription (faster-whisper locally), in the bar.
- Desktop tasks don't need a project folder: a "Desktop" session that uses the global memory.

### 5. Things that need no model
- Quick commands parsed locally: `open <app>`, `scroll down`, `point to <button>`, `show numbers` then
  `click 2` (always reviewed), `stop`.
- Saved workflows: a short list of these commands, replayed with the same checks.

### 6. Windows and Linux
- Windows: UI Automation (via `comtypes`/`pywinauto`-style calls), `SendInput`, focus checks.
- Linux: AT-SPI on X11 (`pyatspi`), `xdotool`; Wayland limited as Opensky does (portal screenshots,
  no synthetic input).

## Risks to settle early
- **macOS permissions and the Python sidecar:** macOS attributes Accessibility/Screen Recording to the
  "responsible" app; the sidecar is started by the app, so it should inherit LocalForge.app's grants,
  but this has to be confirmed on a real Mac in phase 2's first build.
- **Renaming the bundle id** resets those permissions; do it once, in phase 1, before anyone grants them.
- **Testing:** this development sandbox is headless Linux; macOS behaviour can only be checked on the
  owner's Mac, so each phase-2 build carries a short manual checklist.

## Progress

- Phase 1 (rename): done in 20261216.1.
- Phase 2 (desktop control on macOS): built with every rule tested against a fake desktop; the macOS
  driver still has to be tried on a real Mac (permissions, reading controls, clicking, typing).

## Order of work
Phase 1 (rename) → phase 2 (macOS desktop core, fake-driver tests, then a manual checklist on the Mac)
→ 3 → 4 → 5 → 6. Each phase ships as its own version with release notes.
