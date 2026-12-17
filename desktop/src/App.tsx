import { useCallback, useEffect, useRef, useState } from "react";
import { ModeSwitch } from "./ModeSwitch";
import { ListenBadge, useListenMode } from "./ListenMode";
import { approvalPrompt, parseHeard, spokenResult } from "./voicePhrases";
import { invoke } from "@tauri-apps/api/core";
import { getCurrentWebviewWindow } from "@tauri-apps/api/webviewWindow";
import { ask, open } from "@tauri-apps/plugin-dialog";
import { configuredPaidModels } from "./paidModels";
import { BackendStatus } from "./BackendStatus";
import { SetupScreen } from "./SetupScreen";
import { asksUser } from "./needsInput";
import { ModelWizard } from "./ModelWizard";
import { RightPanel } from "./RightPanel";
import { defaultRightOpen, loadPanelOpen, loadPanelWidth, savePanelOpen, savePanelWidth } from "./panelPrefs";
import type { PanelLayout } from "./PanelResize";
import { ApprovalPanel, MessageView, TodoList } from "./components";
import { StatusBar } from "./StatusBar";
import { ForgingIndicator } from "./ForgingIndicator";
import { GoalPanel } from "./GoalPanel";
import { ActiveModelsPanel } from "./ActiveModelsPanel";
import { addError, addUserMessage, applyEvent, initialState, removeApproval, appendBackendLog, backendExited, setWizard } from "./state";
import { SystemPanel } from "./SystemPanel";
import { SlashMenu, matchSlashCommands } from "./SlashMenu";
import { Curtain } from "./Curtain";
import { LeftNav } from "./LeftNav";
import { GettingStarted } from "./GettingStarted";
import { OllamaSetup } from "./OllamaSetup";
import { Launchpad, skipLaunchpad } from "./Launchpad";
import { SignInLink } from "./SignInLink";
import { VoiceButton } from "./VoiceButton";
import { addRecentFolder, loadRecentFolders, removeRecentFolders, seedRecentFolders } from "./recentFolders";
import type { ChatState } from "./state";
import { SignInBanner } from "./SignInBanner";
import { SessionHelp } from "./SessionHelp";
import { ActiveConnectors, ConnectorsDialog } from "./Connectors";
import { UpgradesDialog } from "./UpgradesDialog";
import { PushReview } from "./PushReview";
import "./App.css";

function App() {
  const [chat, setChat] = useState<ChatState>(initialState);
  const [folder, setFolder] = useState<string | null>(null);
  const [missingFolder, setMissingFolder] = useState<string | null>(null);  // a project that was opened but no longer exists
  const [input, setInput] = useState("");
  const [slashActive, setSlashActive] = useState(0);
  const [leftNavOpen, setLeftNavOpen] = useState(() => loadPanelOpen("left", false));
  const [rightOpen, setRightOpen] = useState(() => loadPanelOpen("right", defaultRightOpen()));
  const [leftWidth, setLeftWidth] = useState(() => loadPanelWidth("left"));
  const [rightWidth, setRightWidth] = useState(() => loadPanelWidth("right"));
  const [expanded, setExpanded] = useState<"left" | "right" | null>(null);  // a side panel filling the whole window
  const [setupSkipped, setSetupSkipped] = useState(false);  // "Skip for now" on the first-run setup screen
  const [manageOpen, setManageOpen] = useState(false);  // Models > Accounts & keys: the same screen, opened on purpose
  const [wizardStart, setWizardStart] = useState<{ key: number; step: number; row: string | null }>({ key: 0, step: 0, row: null });  // where the model screen opens (a fresh key remounts it)
  const [wizardEdit, setWizardEdit] = useState(false);  // the model screen was opened on purpose ("Change models"), not shown to a new project
  const [notice, setNotice] = useState<string | null>(null);  // a banner above the chat: a duplicate open, etc.
  const [openElsewhere, setOpenElsewhere] = useState<string[]>([]);  // folders open in some window (lower-cased)
  const [recentFolders, setRecentFolders] = useState<string[]>(() => loadRecentFolders());
  const [attachedImage, setAttachedImage] = useState<{ dataUrl: string; mimeType: string; data: string } | null>(null);
  const endRef = useRef<HTMLDivElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const slashMatches = matchSlashCommands(input.trim());

  // Several windows can be open, each with its own backend. Everything here listens on *this* window,
  // so another window's events never show up in this one.
  useEffect(() => {
    const win = getCurrentWebviewWindow();
    const ps = [
      win.listen<string>("wednesday-event", e => {
        let ev: any;
        try { ev = JSON.parse(e.payload); } catch { return; }
        setChat(s => applyEvent(s, ev));
      }),
      win.listen("wednesday-exit", () => setChat(s => backendExited(s))),
      // Whatever the backend prints to stderr: normally nothing, but a start that
      // fails says why here (a crash, a dyld error) and is shown by BackendStatus.
      win.listen<string>("wednesday-stderr", e => setChat(s => appendBackendLog(s, String(e.payload ?? "")))),
      // Someone (another window, a second launch, `wednesday desktop`) tried to open this project again.
      win.listen<string>("wednesday-duplicate-open", e => {
        const name = String(e.payload ?? "").split(/[\\/]/).filter(Boolean).pop() ?? "This project";
        const text = `You tried to open “${name}” again. It's already open here, so this is the window to use.`;
        setNotice(text);
        setChat(s => applyEvent(s, { type: "system_text", text }));
      }),
      // File menu (the app's menu bar): handled by whatever this window's page currently is.
      win.listen<string>("wednesday-menu", e => menuRef.current(String(e.payload ?? ""))),
    ];
    return () => { ps.forEach(p => p.then(f => f())); };
  }, []);

  // What File menu items do. A ref, so the listener above always calls the current version.
  const menuRef = useRef<(id: string) => void>(() => {});
  menuRef.current = (id: string) => {
    const needsProject = id === "connectors" || id === "llm_upgrades";
    if (needsProject && !(chat.connected && !chat.trustRequired)) {
      setNotice(folder ? "Wait for Wednesday to finish starting, then try again." : "Open a project folder first (File → Open Folder…).");
      return;
    }
    if (id === "open_folder") openFolder();
    else if (id === "close_folder") { if (folder) closeFolder(); else setNotice("No project is open in this window."); }
    else if (id === "new_window") invoke("new_window").catch(err => setNotice(String(err)));
    else if (id === "connectors") setConnectorsOpen(true);
    else if (id === "llm_upgrades") setUpgradesOpen(true);
  };

  // Closing a window with a task still running asks first; closing it stops only its own backend.
  const runningRef = useRef(false);
  runningRef.current = chat.running;
  useEffect(() => {
    const p = getCurrentWebviewWindow().onCloseRequested(async ev => {
      if (!runningRef.current) return;
      const ok = await ask("A task is still running in this window. Close it anyway? The task will be stopped.", { title: "Close window?", kind: "warning" }).catch(() => true);
      if (!ok) ev.preventDefault();
    });
    return () => { p.then(f => f()).catch(() => {}); };
  }, []);

  useEffect(() => { if (folder) endRef.current?.scrollIntoView({ behavior: "smooth" }); }, [chat.messages]);  // eslint-disable-line react-hooks/exhaustive-deps -- not on the intro/launchpad, which should open at its top

  // `useCallback` with no deps keeps this reference stable across renders --
  // without it, this was a new function every render, and since it's a
  // dependency of the two effects below, every state update (even a single
  // streamed token) re-fired them: get_state/memory_list/scratch_list/
  // queue_list sent again on every render, and the system_stats interval
  // torn down and recreated on every render too. That's an unbounded
  // feedback loop -- each response triggers a re-render, which re-sends the
  // requests, which triggers more responses -- and a very plausible reason
  // the app felt slow regardless of the machine it ran on.
  const [signingIn, setSigningIn] = useState(false);
  const [helpOpen, setHelpOpen] = useState(false);
  const [connectorsOpen, setConnectorsOpen] = useState(false);
  const [upgradesOpen, setUpgradesOpen] = useState(false);
  useEffect(() => { if (chat.pushProposal) setConnectorsOpen(false); }, [chat.pushProposal]);  // the review takes over
  const gitStatus = chat.connectors.find(c => c.id === "github")?.status;
  const gitBranch = gitStatus?.is_repo && gitStatus.branch && gitStatus.branch !== "HEAD" ? gitStatus.branch : "";
  const [checking, setChecking] = useState(false);
  const send = useCallback(
    (obj: object) => invoke("send_message", { message: JSON.stringify(obj) }).catch(err => setChat(s => addError(s, String(err)))),
    []
  );

  // A project folder that was deleted, moved or renamed: say so plainly, drop it from Projects,
  // and leave this window ready to open another (no backend is started for it).
  function folderGone(dir: string) {
    invoke("stop_session").catch(() => {});
    setFolder(null);
    setChat({ ...initialState });
    setMissingFolder(dir);
    setRecentFolders(r => removeRecentFolders([dir], r));
  }

  // Closes the project in this window (the files stay where they are); asks first if a task is running.
  async function closeFolder() {
    if (!folder) return;
    if (chat.running) {
      const ok = await ask("A task is still running. Close the project anyway? The task will be stopped.", { title: "Close project?", kind: "warning" }).catch(() => true);
      if (!ok) return;
    }
    await invoke("stop_session").catch(() => {});
    setFolder(null);
    setChat({ ...initialState });
    setMissingFolder(null);
    setWizardEdit(false);
    refreshOpenWindows();
  }

  // Deleted folders leave the Projects list on their own (checked when the window opens and every
  // so often, since a folder can be deleted while the app is open).
  const pruneMissing = useCallback(() => {
    const list = loadRecentFolders();
    if (list.length === 0) return;
    invoke<boolean[]>("folders_exist", { folders: list }).then(exists => {
      const gone = list.filter((_, i) => exists[i] === false);
      if (gone.length) setRecentFolders(r => removeRecentFolders(gone, r));
    }).catch(() => {});
  }, []);
  useEffect(() => { pruneMissing(); const t = setInterval(pruneMissing, 15000); return () => clearInterval(t); }, [pruneMissing]);
  useEffect(() => {
    seedRecentFolders(() => invoke<string[]>("trusted_folders")).then(list => { if (list) setRecentFolders(list); });
  }, []);

  // General mode with no project: a plain assistant in ~/Wednesday (like a chat app).
  async function startChat() {
    try {
      const dir = await invoke<string>("chat_folder");
      await startSessionForFolder(dir, "general");
    } catch (err) { setNotice(`Couldn't start a chat: ${String(err)}`); }
  }

  async function startSessionForFolder(dir: string, mode?: "general") {
    setMissingFolder(null);
    try {
      const [exists] = await invoke<boolean[]>("folders_exist", { folders: [dir] });
      if (exists === false) return folderGone(dir);
    } catch { /* not in the desktop shell: carry on */ }
    // Another window may already have it: that window is brought forward and told; this one stays as it is.
    try {
      if (await invoke<boolean>("folder_open_elsewhere", { folder: dir })) {
        setNotice(`“${dir.split(/[\\/]/).filter(Boolean).pop() ?? dir}” is already open in another window, so that window was brought forward.`);
        return;
      }
    } catch { /* not in the desktop shell: carry on */ }
    setNotice(null);
    setFolder(dir);
    setWizardEdit(false);
    setChat({ ...initialState, backendStartedAt: Date.now() });
    if (!mode) setRecentFolders(r => addRecentFolder(dir, r));  // a chat isn't a project
    try { // No model is passed: the backend uses this project's saved models
      // (.wednesday/models.json), else the user's defaults. Carrying the
      // last folder's model over would override the next folder's own.
      await invoke<string>("start_session", { folder: dir, model: null, mode: mode ?? null });
    } catch (err) {
      if (String(err).startsWith("folder_missing")) return folderGone(dir);
      setChat(s => addError(s, String(err)));
    }
  }

  // Each window is named after its project, and knows which projects are open in windows (for the list).
  useEffect(() => {
    getCurrentWebviewWindow().setTitle(folder ? `${folder.split(/[\\/]/).filter(Boolean).pop() ?? folder} — Wednesday` : "Wednesday").catch(() => {});
  }, [folder]);
  const refreshOpenWindows = useCallback(() => {
    invoke<{ label: string; folder: string }[]>("open_windows").then(rows => setOpenElsewhere(rows.map(r => r.folder.toLowerCase()))).catch(() => {});
  }, []);
  useEffect(() => {
    refreshOpenWindows();
    const t = setInterval(refreshOpenWindows, 4000);
    // Another window may have added a recent folder.
    const onStorage = () => setRecentFolders(loadRecentFolders());
    window.addEventListener("storage", onStorage);
    return () => { clearInterval(t); window.removeEventListener("storage", onStorage); };
  }, [refreshOpenWindows]);
  const openInNewWindow = (dir: string) => { setRecentFolders(r => addRecentFolder(dir, r)); invoke("open_project_window", { folder: dir }).then(refreshOpenWindows).catch(err => setNotice(String(err))); };

  // Set when the app is launched with a folder to open directly (e.g.
  // `wednesday desktop`'s hand-off from a terminal session -- see cli.py's
  // desktop_command and lib.rs's get_initial_folder). Runs once on mount,
  // after startSessionForFolder exists (function declarations hoist within
  // the component body, so this is safe regardless of source order).
  useEffect(() => {
    invoke<string | null>("get_initial_folder").then(initial => {
      if (initial) return startSessionForFolder(initial);
      // A returning user who chose to skip the launchpad goes straight into their last project
      // (one not already open in another window; a deleted one gets the "isn't there" screen).
      if (skipLaunchpad() && getCurrentWebviewWindow().label === "main") {  // a New Window still shows the launchpad
        const last = loadRecentFolders()[0];
        if (last) startSessionForFolder(last);
      }
    }).catch(() => {});
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  async function openFolder() {
    const dir = await open({ directory: true, multiple: false });
    if (typeof dir !== "string") return;
    await startSessionForFolder(dir);
  }

  function pickImage() {
    fileInputRef.current?.click();
  }

  // One image can ride along with a message. It comes from the 📎 button, from pasting
  // (Cmd/Ctrl+V with an image on the clipboard, e.g. a screenshot) or from dropping a file
  // onto the message box.
  function attachImageFile(file: File | null | undefined): boolean {
    if (!file || !file.type.startsWith("image/")) return false;
    const reader = new FileReader();
    reader.onload = () => {
      const dataUrl = String(reader.result ?? "");
      // "data:image/png;base64,AAAA..." -> mime type + bare base64.
      const match = dataUrl.match(/^data:([^;]+);base64,(.*)$/s);
      if (!match) return;
      setAttachedImage({ dataUrl, mimeType: match[1], data: match[2] });
    };
    reader.readAsDataURL(file);
    return true;
  }

  function onImageSelected(e: React.ChangeEvent<HTMLInputElement>) {
    const file = e.target.files?.[0];
    e.target.value = ""; // allow picking the same file again later
    attachImageFile(file);
  }

  function imageFrom(data: DataTransfer | null): File | null {
    if (!data) return null;
    for (const item of Array.from(data.items ?? [])) {
      if (item.kind === "file" && item.type.startsWith("image/")) return item.getAsFile();
    }
    return Array.from(data.files ?? []).find(f => f.type.startsWith("image/")) ?? null;
  }

  function onPaste(e: React.ClipboardEvent<HTMLTextAreaElement>) {
    const file = imageFrom(e.clipboardData);
    if (file && attachImageFile(file)) e.preventDefault();  // an image paste isn't text; ordinary text pastes untouched
  }

  function onDrop(e: React.DragEvent) {
    const file = imageFrom(e.dataTransfer);
    if (file) { e.preventDefault(); attachImageFile(file); }
  }

  // A one-click answer (e.g. "Keep fixing" on a failure card): sent exactly as if it was typed.
  function sayText(text: string) {
    if (!chat.connected || chat.running) return;
    setChat(s => addUserMessage(s, text));
    send({ type: "user_message", text });
  }

  // Listen mode: "Wednesday, ..." is sent as if typed; the reply to a spoken request is read aloud.
  const voiceTurn = useRef(false);
  const planPendingRef = useRef(false);
  planPendingRef.current = chat.planPending;
  const listen = useListenMode({
    onCommand: text => {
      if (!chat.connected || chat.trustRequired) { listen.speak("Open a project first."); return; }
      voiceTurn.current = true;
      setChat(s => addUserMessage(s, text));
      send({ type: "user_message", text, voice: true });
    },
    onStop: () => send({ type: "cancel" }),
    planPending: () => planPendingRef.current,
  });
  useEffect(() => { if (chat.listenRequest) listen.setOn(chat.listenRequest.enabled); /* eslint-disable-next-line */ }, [chat.listenRequest?.n]);
  useEffect(() => { if (listen.error) setNotice(listen.error); }, [listen.error]);
  const wasRunning = useRef(false);
  useEffect(() => {
    if (wasRunning.current && !chat.running && voiceTurn.current) {
      voiceTurn.current = false;
      const last = [...chat.messages].reverse().find(m => m.role === "assistant" || m.role === "error" || m.role === "attention");
      if (last?.text) listen.speak(spokenResult(last.text, chat.planPending ? "plan" : last.role === "assistant" ? "answer" : "error"));
    }
    wasRunning.current = chat.running;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [chat.running]);
  const announced = useRef("");
  useEffect(() => {
    const a = chat.approvals[0];
    if (a && a.id !== announced.current && (listen.state === "on" || listen.state === "awaiting")) {
      announced.current = a.id;
      listen.speak(approvalPrompt(a.title));  // said aloud, answered only by a click
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [chat.approvals]);

  function submit() {
    const text = input.trim();
    if (!text || !chat.connected || chat.trustRequired) return;
    const spoken = parseHeard(text).kind;
    if ((spoken === "on" || spoken === "off") && text.split(/\s+/).length <= 5) {  // "listen mode on" typed
      setInput("");
      listen.setOn(spoken === "on");
      return;
    }
    setChat(s => addUserMessage(s, text, attachedImage?.dataUrl));
    const image = attachedImage ? { mime_type: attachedImage.mimeType, data: attachedImage.data } : undefined;
    setInput("");
    setAttachedImage(null);
    send({ type: "user_message", text, ...(image ? { image } : {}) });
  }

  function decide(id: string, decision: "approve" | "decline" | "always") {
    send({ type: "approval_response", id, decision });
    setChat(s => removeApproval(s, id));
  }

  // Every paid model in play and its role(s): the right-hand panels list these.
  // The chevron tabs toggle a side panel and remember the choice. Only a click is
  // remembered: with no choice yet the right panel just starts closed on a narrow window.
  const runCheck = () => { setChecking(true); send({ type: "session_check_request" }); };
  const openHelp = () => setHelpOpen(true);
  useEffect(() => { setChecking(false); }, [chat.sessionCheck]);
  const signIn = () => { setSigningIn(true); send({ type: "relogin", provider: chat.signinNeeded }); };
  useEffect(() => { setSigningIn(false); if (helpOpen && chat.setupResult?.ok) runCheck(); /* eslint-disable-next-line */ }, [chat.setupResult?.n]);
  const onUpgrade = (action: "check" | "apply" | "research" | "adopt", extra?: { [key: string]: unknown }) =>
    send(action === "check" ? { type: "upgrade_check" } : action === "apply" ? { type: "upgrade_apply" } : action === "research" ? { type: "research_models" } : { type: "research_adopt", ...extra });
  const toggleLeft = () => { const next = !leftNavOpen; setLeftNavOpen(next); savePanelOpen("left", next); };
  const toggleRight = () => { const next = !rightOpen; setRightOpen(next); savePanelOpen("right", next); };
  const sideLayout = (name: "left" | "right"): PanelLayout => ({
    width: name === "left" ? leftWidth : rightWidth,
    expanded: expanded === name,
    onWidth: (w, commit) => { (name === "left" ? setLeftWidth : setRightWidth)(w); if (commit) savePanelWidth(name, w); },
    onToggleExpand: () => {
      if (expanded === name) { setExpanded(null); return; }
      (name === "left" ? setLeftNavOpen : setRightOpen)(true);  // expanding shows it, whatever it was
      setExpanded(name);
    },
  });
  // Esc puts the window back; so does opening the model screen, which needs the centre.
  useEffect(() => {
    if (!expanded) return;
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") setExpanded(null); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [expanded]);
  const needsSetup = !!chat.setup?.needsSetup;
  // The guided model screen takes the centre of the window: automatically for a project
  // with no saved models (right after the trust prompt), and whenever "Change models" is
  // clicked. A project that already has its models but whose orchestrator can't run (a
  // key was removed) gets the plainer sign-in screen instead.
  const wizardActive = chat.wizard === "active" && !chat.trustRequired && !!folder;
  const inlineSetup = !!chat.setup && needsSetup && !setupSkipped && chat.messages.length === 0 && chat.wizard === "done";
  const overlaySetup = !!chat.setup && manageOpen;
  const openWizard = (step = 0, row: string | null = null) => {
    setWizardEdit(true);
    setWizardStart(w => ({ key: w.key + 1, step, row }));
    setChat(s => setWizard(s, "active"));
  };
  const closeWizard = () => setChat(s => setWizard(s, "done"));
  const finishWizard = () => { send({ type: "finish_project_setup" }); closeWizard(); setTimeout(() => inputRef.current?.focus(), 0); };
  // Once something works, forget having skipped setup: if it stops working later, that
  // should start from the banner.
  useEffect(() => { if (!needsSetup) setSetupSkipped(false); }, [needsSetup]);
  // (the orchestrator isn't listed as "in use" while it can't run: nothing is set up)
  const configuredPaid = configuredPaidModels(needsSetup ? "" : chat.model, chat.orchestratorOptions, chat.localModelTargets);

  const lastAssistant = chat.messages.map(m => m.role).lastIndexOf("assistant");
  // The orchestrator's latest reply is asking you something: shown in orange, and the box invites an answer.
  let lastReply = -1;  // the last message that isn't a summary or system note
  for (let i = chat.messages.length - 1; i >= 0; i--) if (chat.messages[i].role !== "summary" && chat.messages[i].role !== "system") { lastReply = i; break; }
  const awaitingInput = !chat.running && lastAssistant >= 0 && lastAssistant === lastReply && asksUser(chat.messages[lastAssistant].text);

  useEffect(() => {
    // Held back until any trust prompt is resolved -- the backend no-ops
    // everything except trust_response until then, so there's nothing yet
    // for these to usefully fetch, and firing them again once trust clears
    // (the dependency below) is what actually populates the sidebar.
    if (chat.connected && !chat.trustRequired) {
      send({ type: "get_state" });
      send({ type: "memory_list" });  // still needed: feeds GoalPanel's goal/narrative
      send({ type: "queue_list" });  // Request the queue list on connect
      send({ type: "connectors_request" });  // this project's connectors, for the right panel
      send({ type: "system_stats" });  // don't wait for the first 5s interval tick
      send({ type: "usage_request" });  // historical usage (previous session, all-time)
      send({ type: "configured_models_request" });  // best-fit local model per modality
      send({ type: "orchestrator_options_request" });  // the header dropdown: installed + keyed/logged-in models
      send({ type: "setup_status_request" });
      send({ type: "budget_request" });  // this month's paid image spending and the limit  // is an orchestrator set up at all? (first-run screen)
      send({ type: "advanced_model_request" });  // per-modality delegate target (auto, or a pinned override)
    }
  }, [chat.connected, chat.trustRequired, send]);

  // A finished task may have switched or committed to a branch: refresh the branch and the Connectors panel.
  useEffect(() => { if (chat.connected && !chat.trustRequired && !chat.running) send({ type: "connectors_request" }); }, [chat.running, chat.connected, chat.trustRequired, send]);

  useEffect(() => {
    if (chat.connected) {
      const interval = setInterval(() => {
        send({ type: "system_stats" });
      }, 5000);
      return () => clearInterval(interval);
    }
  }, [chat.connected, send]);

  return (
    <div className="flex h-full flex-col bg-mx-bg text-mx-mid">
      <header className="flex items-center gap-2 whitespace-nowrap border-b border-mx-dim px-4 py-2 lg:gap-3">
        <span className="shrink-0 font-semibold glow" data-testid="brand">wednesday</span>
        <span className={"h-2 w-2 shrink-0 rounded-full " + (chat.connected ? "bg-mx-bright" : "bg-mx-dim")} title={chat.connected ? "Connected" : "Not connected"} />
        <span className="min-w-0 truncate text-sm text-mx-muted" title={folder ?? ""}>{folder ?? "No folder"}</span>
        {gitBranch && <span className="shrink-0 rounded-sm border border-mx-dim px-1.5 text-xs text-mx-green" data-testid="git-branch" title="Current git branch">⎇ {gitBranch}</span>}
        <span className="flex-1" />
        <button
          type="button"
          disabled={!chat.connected}
          title={needsSetup ? "No model is set up yet" : "Change models"}
          aria-label="Orchestrator model (click to change models)"
          onClick={() => {
            openWizard(0);  // changing models happens in the centre of the window
          }}
          className="min-w-0 max-w-[14rem] shrink truncate rounded-sm border border-mx-dim bg-mx-panel2 px-2 py-1 text-sm text-mx-bright hover:border-mx-mid disabled:opacity-50"
        >
          {needsSetup ? "Set up models…" : chat.model || "model"}
        </button>
        {folder && <ModeSwitch mode={chat.mode} chatFolder={chat.chatFolder} disabled={!chat.connected || chat.running || !!chat.trustRequired}
          onMode={m => send({ type: "set_mode", mode: m })} onOpenProject={openFolder} />}
        <ListenBadge listen={listen} />
        {chat.godMode && (
          <button data-testid="godmode-badge" className="shrink-0 rounded border border-red-500 bg-red-950 px-2 py-0.5 text-sm font-bold text-red-300"
            title="Every change, command, delete and push runs without asking, for this session. Click to turn it off."
            onClick={() => send({ type: "user_message", text: "/godmode off" })}>⚠ GodMode</button>
        )}
        <label className="flex shrink-0 items-center gap-1 text-sm"><input type="checkbox" checked={chat.autoApprove} disabled={!chat.connected} onChange={e => send({ type: "set_auto", enabled: e.target.checked })} />Auto-approve</label>
        <button className="shrink-0 rounded-sm border border-mx-dim bg-mx-panel2 px-3 py-1 text-sm text-mx-green hover:border-mx-mid hover:text-mx-bright disabled:opacity-50" data-testid="connectors-button" disabled={!chat.connected || !!chat.trustRequired} title="Connect GitHub and other services to this project" onClick={() => setConnectorsOpen(true)}>
          Connectors
        </button>
        <button className="hidden shrink-0 rounded-sm border border-mx-dim bg-mx-panel2 px-3 py-1 text-sm text-mx-green hover:border-mx-mid hover:text-mx-bright xl:inline-block" title="Also in File → Open Folder… (⌘O)" onClick={openFolder}>Open folder…</button>
        <button className="hidden shrink-0 rounded-sm border border-mx-dim bg-mx-panel2 px-3 py-1 text-sm text-mx-green hover:border-mx-mid hover:text-mx-bright xl:inline-block" title="Open another project in its own window (also File → New Window)" data-testid="new-window" onClick={() => invoke("new_window").catch(err => setNotice(String(err)))}>New window</button>
      </header>
      {notice && (
        <div role="status" data-testid="window-notice" className="flex items-center justify-between gap-3 border-b border-mx-amber bg-mx-panel2 px-4 py-1.5 text-xs text-mx-amber">
          <span>{notice}</span>
          <button type="button" className="shrink-0 rounded-sm border border-mx-amber px-2 py-0.5 hover:text-mx-bright" onClick={() => setNotice(null)}>OK</button>
        </div>
      )}
      {chat.status && <div className="border-b border-mx-dim px-4 py-1 text-xs text-mx-muted">{chat.status}</div>}
      {folder && !chat.connected && chat.backendExited && !chat.trustDeclined && chat.messages.length > 0 && (
        <div className="flex items-center gap-3 border-b border-mx-red bg-mx-panel px-4 py-1 text-xs text-mx-red" role="alert" data-testid="backend-lost">
          <span>The Wednesday backend stopped, so nothing more will run.{chat.backendLog.length ? ` Last message: ${chat.backendLog[chat.backendLog.length - 1].slice(0, 160)}` : ""}</span>
          <button type="button" className="rounded-sm border border-mx-red px-2 py-0.5 hover:text-mx-bright" onClick={() => startSessionForFolder(folder)}>Restart</button>
        </div>
      )}
      {folder && needsSetup && !inlineSetup && !overlaySetup && !wizardActive && chat.wizard === "done" && !chat.trustRequired && (
        <div className="flex items-center gap-3 border-b border-mx-amber bg-mx-panel px-4 py-1 text-xs text-mx-amber" role="alert" data-testid="setup-banner">
          <span>No model is set up yet, so tasks will fail{chat.setup?.orchestrator.reason ? `: ${chat.setup.orchestrator.reason}` : ""}.</span>
          <button type="button" className="rounded-sm border border-mx-amber px-2 py-0.5 hover:text-mx-bright" onClick={() => openWizard(0)}>Set up</button>
        </div>
      )}
      <div className="flex min-h-0 flex-1">
        {expanded !== "right" && <LeftNav
          layout={sideLayout("left")}
          open={leftNavOpen}
          onToggle={toggleLeft}
          recentFolders={recentFolders}
          currentFolder={folder}
          onSelectFolder={startSessionForFolder}
          onOpenInNewWindow={openInNewWindow}
          onRemoveFolder={f => setRecentFolders(r => removeRecentFolders([f], r))}
          onCloseFolder={closeFolder}
          openElsewhere={openElsewhere}
          onOpenDialog={openFolder}
          frontier={chat.model}
          targets={chat.localModelTargets}
          connected={chat.connected}
          source={chat.modelsSource}
          onChange={which => (which && which !== "frontier" ? openWizard(1, which) : openWizard(0))}
          onManageAccounts={() => { setManageOpen(true); send({ type: "setup_status_request" }); }}
          onHelp={openHelp}
          upgrade={chat.upgrade}
          decision={chat.decision}
          localModels={(chat.setup?.ollama.models ?? []).map(m => m.name)}
          onDecision={(action, model) => send(action === "set" ? { type: "set_decision_model", model } : { type: "pull_model", model, ctx: "decision", use_as: { decision: true } })}
          banner={<SignInBanner compact provider={chat.signinNeeded} busy={signingIn} message={chat.setupResult && !chat.setupResult.ok ? chat.setupResult.message : undefined} onSignIn={signIn} onHelp={openHelp} />}
          pulls={chat.pulls}
        />}
        <main className={"min-w-0 flex-1 flex-col " + (expanded ? "hidden" : "flex")}>
          <div className="flex-1 overflow-y-auto px-4 py-3">
            {chat.projectBusy ? (
              <div className="flex h-full flex-col items-center justify-center gap-3 px-6 text-center" data-testid="project-busy">
                <h1 className="text-sm font-semibold uppercase tracking-widest text-mx-amber glow">Already open</h1>
                <p className="max-w-md text-sm text-mx-mid">{chat.projectBusy}</p>
                <p className="max-w-md text-xs text-mx-muted">A project can be open in only one window at a time. Switch to that window, or close it and try again.</p>
                <button type="button" className="rounded-sm border border-mx-mid px-3 py-1 text-xs text-mx-green hover:border-mx-bright" onClick={openFolder}>Open a different folder…</button>
              </div>
            ) : !folder ? (
              <div className={"flex min-h-full flex-col justify-center gap-3 " + (missingFolder ? "items-center px-6 text-center" : "")} data-testid="no-folder">
                {missingFolder ? (
                  <>
                    <h1 className="text-sm font-semibold uppercase tracking-widest text-mx-amber glow">That folder isn't there any more</h1>
                    <p className="max-w-md break-all font-mono text-xs text-mx-muted" data-testid="missing-folder">{missingFolder}</p>
                    <p className="max-w-md text-xs text-mx-mid">It may have been deleted, moved or renamed. It was taken off your Projects list. If it was moved, open it from its new place.</p>
                  </>
                ) : (
                  <Launchpad recent={recentFolders} openElsewhere={openElsewhere} onOpen={dir => startSessionForFolder(dir)} onOpenFolder={openFolder} onChat={startChat} />
                )}
                {missingFolder && (
                  <button type="button" onClick={openFolder} data-testid="open-folder-cta"
                    className="rounded-sm border border-mx-green px-4 py-2 text-sm font-semibold text-mx-green hover:text-mx-bright">
                    Open another folder…
                  </button>
                )}
              </div>
            ) : !chat.connected && !chat.trustRequired && chat.messages.length === 0 ? (
              <BackendStatus
                folder={folder}
                log={chat.backendLog}
                exited={chat.backendExited}
                startedAt={chat.backendStartedAt}
                trustDeclined={chat.trustDeclined}
                onRetry={() => startSessionForFolder(folder)}
              />
            ) : chat.trustRequired ? (
              <div className="flex h-full flex-col items-center justify-center gap-3 px-6 text-center">
                <h1 className="text-sm font-semibold uppercase tracking-widest text-mx-amber glow">Trust this folder?</h1>
                <p className="max-w-md font-mono text-xs text-mx-muted">{chat.trustRequired}</p>
                <p className="max-w-md text-xs text-mx-mid">
                  Wednesday hasn't run here before. Trusting it lets the orchestrator read, create, change, move
                  and delete files in this folder and run commands in it -- each change still asks for approval
                  first (or Auto-approve) unless you decline here.
                </p>
                <div className="flex gap-2 pt-2">
                  <button
                    className="rounded-sm border border-mx-mid bg-transparent px-4 py-2 text-sm text-mx-green hover:border-mx-bright hover:text-mx-bright"
                    onClick={() => send({ type: "trust_response", trust: true })}
                  >
                    Trust this folder
                  </button>
                  <button
                    className="rounded-sm border border-mx-red bg-transparent px-4 py-2 text-sm text-mx-red hover:border-mx-bright hover:text-mx-bright"
                    onClick={() => send({ type: "trust_response", trust: false })}
                  >
                    Cancel
                  </button>
                </div>
              </div>
            ) : wizardActive ? (
              <ModelWizard key={wizardStart.key} chat={chat} send={send} mode={wizardEdit ? "edit" : "new"} startStep={wizardStart.step} startRow={wizardStart.row} onClose={closeWizard} onFinish={finishWizard} />
            ) : inlineSetup && chat.setup ? (
              <SetupScreen status={chat.setup} result={chat.setupResult} connected={chat.connected} send={send} onSkip={() => setSetupSkipped(true)} ollamaInstall={chat.ollamaInstall} cliInstall={chat.cliInstall} />
            ) : chat.messages.length === 0 && chat.mode === "general" ? (
              <div className="mx-auto mt-16 max-w-lg text-center" data-testid="general-start">
                <h2 className="text-lg font-semibold uppercase tracking-widest text-mx-bright glow">Ask me anything</h2>
                <p className="mt-2 text-sm text-mx-muted">General mode: a plain assistant. I can look things up on the web, write and explain, and{chat.desktop?.enabled ? " work your Mac's apps when you allow it" : " (with /control on) work your Mac's apps"}. Switch to <b>Project</b> to work on code in a folder.</p>
              </div>
            ) : chat.messages.length === 0 ? (
              <GettingStarted
                folderName={(folder ?? "").split("/").filter(Boolean).pop() ?? "this folder"}
                checks={chat.setupChecks}
                connected={chat.connected && !chat.trustRequired}
                onRequestChecks={() => send({ type: "setup_checks_request" })}
                onFix={which => openWizard(which === "planner" ? 0 : 1)}
                onExample={text => { setInput(text); inputRef.current?.focus(); }}
                onOpenWizard={() => openWizard(0)}
                ollamaSlot={chat.setup ? <OllamaSetup ollama={chat.setup.ollama} progress={chat.ollamaInstall} send={send} compact /> : undefined}
              />
            ) : chat.messages.map((m, i) => <MessageView key={i} message={m} thinking={chat.running && i === lastAssistant} awaitingInput={awaitingInput && i === lastAssistant} onPlan={i === lastAssistant && chat.planPending ? action => send({ type: "plan_response", action }) : undefined}
              live={m.role === "attention" && !chat.running && !chat.messages.slice(i + 1).some(n => n.role === "user")} onSay={sayText} />)}
            <div ref={endRef} />
          </div>
          {chat.running && (
            <ForgingIndicator activity={chat.activity} waitingFor={chat.approvals[0]?.title} queued={chat.queue.length} />
          )}
          {chat.queue.length > 0 && (
            <div className="border-b border-mx-dim px-3 py-1 bg-mx-panel2 text-xs">
              <div className="flex items-center justify-between">
                <span className="font-semibold">Queued: {chat.queue.length}</span>
                <button className="rounded-sm border border-mx-red bg-transparent px-2 py-0.5 text-xs text-mx-red hover:border-mx-bright hover:text-mx-bright" onClick={() => send({ type: "queue_clear" })}>Clear</button>
              </div>
              {chat.queue.map((q, i) => (
                <div key={i} className="flex items-center gap-2 text-mx-mid">
                  <span className="min-w-0 flex-1 truncate">{q}</span>
                  {chat.running && <button className="shrink-0 rounded-sm border border-mx-dim px-1.5 text-[11px] text-mx-mid hover:border-mx-bright hover:text-mx-bright" title="Hand this to the task that's running now" onClick={() => send({ type: "queue_to_note", index: i })}>Send to running task</button>}
                </div>
              ))}
            </div>
          )}
          <ApprovalPanel approvals={chat.approvals} onDecide={decide} />
          {chat.pushProposal && (
            <PushReview
              proposal={chat.pushProposal}
              onConfirm={(message, confirmMain) => { send({ type: "push_confirm", id: chat.pushProposal!.id, message, confirm_main: confirmMain }); setChat(s => ({ ...s, pushProposal: null })); }}
              onCancel={() => { send({ type: "push_cancel", id: chat.pushProposal!.id }); setChat(s => ({ ...s, pushProposal: null })); }}
            />
          )}
          <SlashMenu matches={slashMatches} activeIndex={slashActive} onPick={name => { setInput(name + " "); setSlashActive(0); }} />
          {attachedImage && (
            <div className="mx-3 mt-2 flex items-center gap-2 rounded-sm border border-mx-dim bg-mx-panel2 p-2">
              <img src={attachedImage.dataUrl} alt="attached" className="h-14 w-14 rounded-sm border border-mx-dim object-cover" />
              <span className="text-xs text-mx-muted">Image attached</span>
              <button
                type="button"
                className="ml-auto rounded-sm border border-mx-red px-2 py-0.5 text-xs text-mx-red hover:border-mx-bright hover:text-mx-bright"
                onClick={() => setAttachedImage(null)}
              >
                Remove
              </button>
            </div>
          )}
          <SignInBanner provider={chat.signinNeeded} busy={signingIn} message={chat.setupResult && !chat.setupResult.ok ? chat.setupResult.message : undefined} onSignIn={signIn} onHelp={openHelp} />
          <div className="flex gap-2 border-t border-mx-dim p-3">
            <input ref={fileInputRef} type="file" accept="image/*" className="hidden" onChange={onImageSelected} />
            <button
              type="button"
              title="Attach an image (or paste or drop one into the box). Needs a vision-capable orchestrator."
              disabled={!chat.connected || !!chat.trustRequired}
              onClick={pickImage}
              className="self-end rounded-sm border border-mx-dim bg-mx-panel2 px-3 py-2 text-sm text-mx-mid hover:border-mx-mid hover:text-mx-bright disabled:border-mx-dim disabled:text-mx-muted"
            >
              📎
            </button>
            <VoiceButton value={input} onChange={setInput} send={send} transcript={chat.voiceTranscript} disabled={!chat.connected || !!chat.trustRequired} />
            <textarea
              ref={inputRef}
              rows={3}
              className={"flex-1 resize-none rounded border bg-mx-panel2 p-2 text-sm " + (awaitingInput || chat.planPending ? "border-mx-amber" : "border-mx-dim")}
              placeholder={chat.trustRequired ? "Trust this folder above to start" : chat.planPending ? "Approve the plan, or say what to change…" : awaitingInput ? "Answer Wednesday's question…" : chat.connected ? (chat.messages.length === 0 ? "Describe what you want to build or change…  (type / for commands; paste or drop an image)" : "Ask Wednesday, or type / for commands. Paste or drop an image to attach it…") : folder ? (chat.backendExited ? "Wednesday isn't running" : "Waiting for Wednesday to start…") : "Open a folder to start"}
              value={input}
              onChange={e => { setInput(e.target.value); setSlashActive(0); }}
              onPaste={onPaste}
              onDrop={onDrop}
              onDragOver={e => { if (Array.from(e.dataTransfer.items ?? []).some(i => i.kind === "file")) e.preventDefault(); }}
              onKeyDown={e => {
                if (slashMatches.length > 0 && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
                  e.preventDefault();
                  const dir = e.key === "ArrowDown" ? 1 : -1;
                  setSlashActive(i => (i + dir + slashMatches.length) % slashMatches.length);
                  return;
                }
                if (slashMatches.length > 0 && e.key === "Tab") {
                  e.preventDefault();
                  setInput(slashMatches[slashActive].name + " ");
                  return;
                }
                if (e.key === "Enter" && !e.shiftKey) {
                  e.preventDefault();
                  const exact = slashMatches.some(m => m.name === input.trim());
                  if (slashMatches.length > 0 && !exact) {
                    setInput(slashMatches[slashActive].name + " ");
                    return;
                  }
                  submit();
                }
              }}
            />
            {chat.running && <button className="self-end rounded-sm border border-mx-red bg-transparent px-4 py-2 text-sm text-mx-red hover:border-mx-bright hover:text-mx-bright" onClick={() => send({ type: "cancel" })}>Stop</button>}
            <button className="self-end rounded-sm border border-mx-mid bg-transparent px-4 py-2 text-sm text-mx-green hover:border-mx-bright hover:text-mx-bright disabled:border-mx-dim disabled:text-mx-muted" disabled={!chat.connected || !!chat.trustRequired || !input.trim()} onClick={submit}>Send</button>
          </div>
        </main>
        {/* Requested order: Overall goal, pending task (plan), active LLMs, usage and cost. */}
        {expanded !== "left" && <RightPanel open={rightOpen} onToggle={toggleRight} layout={sideLayout("right")}>
          {chat.mode !== "general" && <Curtain title="Overall goal"><GoalPanel memory={chat.memory} onItem={(action, index) => send({ type: "memory_item", action, index })} onGoal={text => send({ type: "goal_set", text })} /></Curtain>}
          <Curtain title="Plan"><TodoList todos={chat.todos} queued={chat.queue} /></Curtain>
          <Curtain title={chat.queue.length + chat.pendingNotes.length ? `Queue (${chat.queue.length + chat.pendingNotes.length})` : "Queue"}>
            <div data-testid="queue-panel">
              {chat.pendingNotes.length > 0 && (
                <div className="mb-2" data-testid="pending-notes">
                  <p className="text-[11px] uppercase tracking-wide text-mx-muted">Sent to the running task</p>
                  <ul className="space-y-1 text-xs">
                    {chat.pendingNotes.map((n, i) => <li key={i} className="break-words text-mx-mid">↳ {n.text} <span className="text-mx-muted">{n.read ? "· read" : "· waiting for its next step"}</span></li>)}
                  </ul>
                </div>
              )}
              {chat.queue.length === 0 ? (
                <p className="text-xs text-mx-muted italic">Nothing waiting. What you send while a task runs lines up here and starts when it finishes.</p>
              ) : (
                <>
                  <ol className="space-y-1 text-xs">
                    {chat.queue.map((q, i) => (
                      <li key={i} className="flex gap-2 text-mx-mid"><span className="text-mx-muted" aria-hidden>{i + 1}.</span><span className="min-w-0 flex-1 break-words">{q}</span>{chat.running && <button className="shrink-0 rounded-sm border border-mx-dim px-1.5 text-[11px] text-mx-mid hover:border-mx-bright hover:text-mx-bright" onClick={() => send({ type: "queue_to_note", index: i })}>Send now</button>}</li>
                    ))}
                  </ol>
                  <button className="mt-2 rounded-sm border border-mx-red bg-transparent px-2 py-0.5 text-xs text-mx-red hover:border-mx-bright hover:text-mx-bright" onClick={() => send({ type: "queue_clear" })}>Clear queue</button>
                </>
              )}
            </div>
          </Curtain>
          <Curtain title="Active LLMs">
            <ActiveModelsPanel
              usage={chat.usage}
              configuredModels={chat.configuredModels}
              localModelTargets={chat.localModelTargets}
              configuredPaid={configuredPaid}
              orchestrator={chat.model}
            />
          </Curtain>
          <Curtain title="Connectors"><ActiveConnectors items={chat.connectors} busy={chat.running} onManage={() => setConnectorsOpen(true)} onUpload={() => send({ type: "connector_upload", id: "github", message: "" })} onPull={() => send({ type: "connector_pull" })} /></Curtain>
          <Curtain title="System"><SystemPanel stats={chat.systemStats} /></Curtain>
        </RightPanel>}
      </div>
      {upgradesOpen && <UpgradesDialog upgrade={chat.upgrade} pulls={chat.pulls} connected={chat.connected} onUpgrade={onUpgrade} onClose={() => setUpgradesOpen(false)}
        installed={chat.installedModels} deleteResult={chat.deleteResult} taskRunning={chat.running}
        onRefreshInstalled={() => send({ type: "installed_models_request" })} onRemove={name => send({ type: "delete_model", model: name })} />}
      {connectorsOpen && <ConnectorsDialog items={chat.connectors} result={chat.connectorResult} send={send} running={chat.running} repos={chat.githubRepos} desktop={chat.desktop} onClose={() => setConnectorsOpen(false)} />}
      {chat.signinLink && (
        <div className="fixed left-1/2 top-16 z-[70] w-[min(28rem,calc(100vw-2rem))] -translate-x-1/2 shadow-lg" role="dialog" aria-label="Signing in">
          <SignInLink link={chat.signinLink} send={send} />
        </div>
      )}
      {helpOpen && (
        <SessionHelp
          check={chat.sessionCheck} checking={checking} signingIn={signingIn} provider={chat.signinNeeded || "anthropic"}
          onRun={runCheck} onSignIn={() => { setSigningIn(true); send({ type: "relogin", provider: chat.signinNeeded || "anthropic" }); }}
          onKeys={() => { setHelpOpen(false); setManageOpen(true); send({ type: "setup_status_request" }); }}
          onSwitch={() => { setHelpOpen(false); openWizard(0); }}
          onClose={() => setHelpOpen(false)}
        />
      )}
      {overlaySetup && chat.setup && (
        <div className="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-black/80 p-6" role="dialog" aria-modal="true" aria-label="Accounts and keys" data-testid="setup-overlay">
          <div className="w-full max-w-xl rounded-sm border border-mx-mid bg-mx-bg">
            <SetupScreen status={chat.setup} result={chat.setupResult} connected={chat.connected} send={send} onSkip={() => setManageOpen(false)} skipLabel="Close" mode="manage" ollamaInstall={chat.ollamaInstall} cliInstall={chat.cliInstall} />
          </div>
        </div>
      )}
      <StatusBar folder={folder} connected={chat.connected} running={chat.running} model={chat.model} version={chat.version} autoApprove={chat.autoApprove} todoCount={chat.todos.length} doneCount={chat.todos.filter(t => t.status === "completed").length} onCancel={() => send({ type: "cancel" })} />
    </div>
  );
}

export default App;
