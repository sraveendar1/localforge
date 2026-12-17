// Listen mode: Wednesday listens for its name ("Wednesday, open Safari"), sends what follows by itself, and reads short replies
// aloud. Two steps: open Wednesday, say "listen mode on" (or click the Listen button). Off again by saying
// "listen mode off", clicking the badge, or /listen off. Approvals stay click-only (a voice can be misheard,
// or come from a video playing). What a phrase means lives in voicePhrases.ts; this is the microphone part.
//
// At launch, once listen mode has been used, Wednesday listens only for "listen mode on" ("armed"), so the
// two steps work by voice from then on; the badge's ✕ (or "Don't listen at launch") stops that.
import { useCallback, useEffect, useRef, useState } from "react";
import { parseHeard, isListenModeOn, speakable, VOICE_APPROVAL_REFUSED } from "./voicePhrases";

export type ListenState = "off" | "armed" | "on" | "awaiting";
const AT_LAUNCH = "wednesday.listenAtLaunch";
const AWAIT_MS = 8000;  // after a bare "Wednesday", how long the next phrase counts as the request
// Lag fixes (reported: "a lot of lag on listening mode"). WebKit's final result arrives 1-3s after you stop
// talking, so a partial result that already means something is acted on after SETTLE_MS of no change.
const SETTLE_MS = 900;
const EARLY = new Set(["command", "stop", "off", "on"]);
// Keeping the microphone alive (reported: "it's not actively listening"). WebKit refuses a start() that comes
// too soon after an end, and in continuous mode can stop delivering words without ever firing onend. So a
// refused start is retried with growing pauses, and a watchdog restarts a recognizer that has heard nothing
// for STALL_MS (and starts one when none is running). Only many quick failures in a row give up.
const RESTART_DELAYS = [250, 500, 1500, 4000];
const GIVE_UP_AFTER = 8;          // quick failures within FAILURE_WINDOW_MS
const FAILURE_WINDOW_MS = 30000;
const WATCH_MS = 3000;
const stallMs = () => Number((window as any).__wednesdayListenStallMs) || 30000;
// speechSynthesis sometimes never fires onend (WebKit); without this the microphone never came back.
const speechTimeout = (line: string) => 2000 + line.split(/\s+/).length * 450;

type Recognizer = {
  lang: string; continuous: boolean; interimResults: boolean;
  start(): void; abort(): void;
  onresult: ((e: any) => void) | null; onerror: ((e: any) => void) | null; onend: (() => void) | null;
};

function makeRecognizer(): Recognizer | null {
  const w = window as any;
  const Ctor = w.SpeechRecognition || w.webkitSpeechRecognition;
  return Ctor ? new Ctor() : null;
}

function load(key: string): boolean {
  try { return localStorage.getItem(key) === "1"; } catch { return false; }
}
function save(key: string, on: boolean) {
  try { if (on) localStorage.setItem(key, "1"); else localStorage.removeItem(key); } catch { /* not remembered */ }
}

export type Listen = {
  state: ListenState;
  error: string;
  atLaunch: boolean;
  setOn: (on: boolean) => void;
  stopAtLaunch: () => void;
  speak: (text: string) => void;
};

// `planPending`: a proposed plan is waiting. "Wednesday, go ahead" then approves the plan (it's a reply in the chat,
// like typing it); approval cards for changes, commands and clicks stay click-only.
export function useListenMode({ onCommand, onStop, planPending }: { onCommand: (text: string) => void; onStop: () => void; planPending?: () => boolean }): Listen {
  const [state, setState] = useState<ListenState>(() => (load(AT_LAUNCH) && makeRecognizer() ? "armed" : "off"));
  const [error, setError] = useState("");
  const [atLaunch, setAtLaunch] = useState(() => load(AT_LAUNCH));
  const stateRef = useRef(state);
  const recRef = useRef<Recognizer | null>(null);
  const speakingRef = useRef(false);
  const endsRef = useRef<number[]>([]);
  const lastEventRef = useRef(0);      // when the recognizer last showed it was alive
  const restartTimer = useRef<number | undefined>(undefined);
  const awaitTimer = useRef<number | undefined>(undefined);
  const handlers = useRef({ onCommand, onStop, planPending });
  handlers.current = { onCommand, onStop, planPending };

  const go = useCallback((next: ListenState) => { stateRef.current = next; setState(next); }, []);

  // `ack`: a short acknowledgement ("Listening.") that can't be mistaken for a request (no wake word), so the
  // microphone stays on; stopping and restarting it costs about a second, and the next request was lost.
  const speak = useCallback((text: string, ack = false) => {
    const line = speakable(text);
    const synth = (window as any).speechSynthesis as SpeechSynthesis | undefined;
    if (!line || !synth) return;
    if (!ack) {
      speakingRef.current = true;
      recRef.current?.abort();  // don't hear our own reply; onend restarts once speaking is done
    }
    let finished = false;
    const done = () => {
      if (finished) return;
      finished = true; window.clearTimeout(guard);
      if (!ack) { speakingRef.current = false; start(); }
    };
    const guard = window.setTimeout(() => { try { synth.cancel(); } catch { /* */ } done(); }, speechTimeout(line));
    try {
      if (synth.speaking || synth.pending) synth.cancel();
      const u = new SpeechSynthesisUtterance(line);
      u.onend = u.onerror = done;
      synth.speak(u);
    } catch {
      done();  // no voice available: the reply is on screen anyway; keep listening
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const heard = useCallback((phrase: string) => {
    const now = stateRef.current;
    if (now === "armed") {  // at launch only "listen mode on" does anything
      if (isListenModeOn(phrase)) { go("on"); speak("Listening.", true); }
      return;
    }
    const meaning = parseHeard(phrase, now === "awaiting");
    if (meaning.kind !== "wake" && now === "awaiting") { window.clearTimeout(awaitTimer.current); go("on"); }
    switch (meaning.kind) {
      case "off": go(load(AT_LAUNCH) ? "armed" : "off"); speak("Listen mode off.", true); return;
      case "on": speak("Listen mode is already on.", true); return;
      case "stop": handlers.current.onStop(); speak("Stopping.", true); return;
      case "approve_by_voice":
        if (handlers.current.planPending?.()) { handlers.current.onCommand("Go ahead"); return; }
        speak(VOICE_APPROVAL_REFUSED); return;
      case "wake":
        go("awaiting");
        window.clearTimeout(awaitTimer.current);
        awaitTimer.current = window.setTimeout(() => { if (stateRef.current === "awaiting") go("on"); }, AWAIT_MS);
        // No spoken "Yes?": the microphone is off while Wednesday speaks, so the request said right after
        // the name was lost and had to be repeated (reported). The badge shows "Yes?…" instead.
        return;
      case "command": handlers.current.onCommand(meaning.text); return;
      default: return;
    }
  }, [go, speak]);

  const start = useCallback(() => {
    if (!mounted.current || stateRef.current === "off" || speakingRef.current || recRef.current) return;
    const r = makeRecognizer();
    if (!r) { setError("Voice isn't available in this window. Use the system's dictation (press Fn twice) instead."); go("off"); return; }
    r.lang = navigator.language || "en-US";
    r.continuous = true;
    r.interimResults = true;
    // Partial results acted on early, by position. Recognizers reuse a position for the next phrase, so its
    // final is skipped only when it's the same phrase (it starts with what was already acted on).
    const early = new Map<number, string>();
    const norm = (t: string) => t.toLowerCase().replace(/[^a-z0-9 ]+/g, "").replace(/\s+/g, " ").trim();
    const isEarly = (i: number, text: string) => { const done = early.get(i); return done !== undefined && norm(text).startsWith(done); };
    let settle: number | undefined;
    const alive = () => { lastEventRef.current = Date.now(); };
    (r as any).onstart = (r as any).onaudiostart = (r as any).onsoundstart = (r as any).onspeechstart = alive;
    r.onresult = (e: any) => {
      alive();
      for (let i = e.resultIndex; i < e.results.length; i++) {
        const text = String(e.results[i][0]?.transcript ?? "");
        const final = !!e.results[i].isFinal;
        if (isEarly(i, text)) { if (final) early.delete(i); continue; }
        early.delete(i);
        window.clearTimeout(settle);
        if (final) { heard(text); continue; }
        // A partial result: if it already means something, act once it has stopped changing.
        const now = stateRef.current;
        const kind = now === "armed" ? (isListenModeOn(text) ? "on" : "ignore") : parseHeard(text, now === "awaiting").kind;
        if (EARLY.has(kind)) {
          settle = window.setTimeout(() => {
            if (recRef.current !== r) return;
            early.set(i, norm(text)); heard(text);
          }, SETTLE_MS);
        }
      }
    };
    r.onerror = (e: any) => {
      if (e?.error === "not-allowed" || e?.error === "service-not-allowed") {
        setError("Wednesday isn't allowed to use the microphone or speech recognition. Allow it in System Settings → Privacy & Security (Microphone and Speech Recognition), then turn listen mode on again.");
        go("off");
      }
    };
    r.onend = () => {
      if (recRef.current === r) recRef.current = null;
      if (!mounted.current || stateRef.current === "off" || speakingRef.current) return;
      // The recognizer stops after a pause: start again. An end soon after its start counts as a failure.
      restart(Date.now() - startedAt < 1500);
    };
    recRef.current = r;
    const startedAt = Date.now();
    lastEventRef.current = startedAt;
    try { r.start(); } catch { recRef.current = null; restart(true); }  // refused (too soon after the last one): try again
  }, [go, heard]);

  // Start again after `delay`; quick failures back off, and only many in a row give up.
  const restart = useCallback((failed: boolean) => {
    const now = Date.now();
    if (failed) endsRef.current = [...endsRef.current.filter(t => now - t < FAILURE_WINDOW_MS), now];
    else endsRef.current = [];
    const fails = endsRef.current.length;
    if (fails >= GIVE_UP_AFTER) {
      setError("Voice keeps stopping in this window; listen mode was switched off. Turn it on again with the Listen button.");
      go("off");
      return;
    }
    window.clearTimeout(restartTimer.current);
    const delay = RESTART_DELAYS[Math.min(Math.max(fails - 1, 0), RESTART_DELAYS.length - 1)];
    restartTimer.current = window.setTimeout(() => { restartTimer.current = undefined; startRef.current(); }, delay);
  }, [go]);
  const startRef = useRef<() => void>(() => {});
  startRef.current = start;

  // The watchdog: a recognizer that has gone quiet without ending is replaced, and one is started when none runs.
  useEffect(() => {
    if (state === "off") return;
    const tick = () => {
      if (!mounted.current || stateRef.current === "off" || speakingRef.current || restartTimer.current !== undefined) return;
      const r = recRef.current;
      if (!r) { startRef.current(); return; }
      if (Date.now() - lastEventRef.current > stallMs()) {
        recRef.current = null;
        try { r.abort(); } catch { /* already gone */ }
        startRef.current();
      }
    };
    const id = window.setInterval(tick, WATCH_MS);
    const back = () => { if (document.visibilityState !== "hidden") tick(); };
    window.addEventListener("focus", back);
    document.addEventListener("visibilitychange", back);
    return () => { window.clearInterval(id); window.removeEventListener("focus", back); document.removeEventListener("visibilitychange", back); };
  }, [state]);

  useEffect(() => {
    if (state === "off") { window.clearTimeout(restartTimer.current); restartTimer.current = undefined; recRef.current?.abort(); recRef.current = null; return; }
    start();
  }, [state, start]);
  // Unmounting stops the microphone without changing the chosen state (React may unmount and mount again).
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    if (stateRef.current !== "off") start();
    return () => { mounted.current = false; const r = recRef.current; recRef.current = null; r?.abort(); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const setOn = useCallback((on: boolean) => {
    setError("");
    if (on) {
      if (!makeRecognizer()) { setError("Voice isn't available in this window. Use the system's dictation (press Fn twice) instead."); return; }
      save(AT_LAUNCH, true); setAtLaunch(true);  // from now on, "listen mode on" works right after launch
      go("on");
      speak("Listening.", true);
    } else {
      go(load(AT_LAUNCH) ? "armed" : "off");
      speak("Listen mode off.", true);
    }
  }, [go, speak]);

  const stopAtLaunch = useCallback(() => {
    save(AT_LAUNCH, false); setAtLaunch(false);
    if (stateRef.current === "armed") go("off");
  }, [go]);

  return { state, error, atLaunch, setOn, stopAtLaunch, speak };
}

export function ListenBadge({ listen }: { listen: Listen }) {
  const base = "shrink-0 rounded-sm border px-2 py-0.5 text-sm ";
  if (listen.state === "on" || listen.state === "awaiting") {
    return (
      <button data-testid="listen-badge" className={base + "border-mx-green bg-mx-panel2 text-mx-bright"} onClick={() => listen.setOn(false)}
        title="Listen mode is on: say “Wednesday”, then what you want. Click (or say “listen mode off”) to stop listening.">
        <span className="text-mx-red">●</span> {listen.state === "awaiting" ? "Yes?…" : "Listening"}
      </button>
    );
  }
  if (listen.state === "armed") {
    return (
      <span className="flex shrink-0 items-center gap-1" data-testid="listen-armed">
        <button className={base + "border-mx-dim bg-mx-panel2 text-mx-muted hover:text-mx-bright"} onClick={() => listen.setOn(true)}
          title="Wednesday is listening only for “listen mode on”. Click to turn listen mode on now.">
          <span className="text-mx-amber">●</span> Say “listen mode on”
        </button>
        <button className="text-xs text-mx-muted hover:text-mx-bright" onClick={listen.stopAtLaunch} data-testid="listen-stop-at-launch"
          title="Don't listen for “listen mode on” when Wednesday opens (turn it on with the Listen button instead)">✕</button>
      </span>
    );
  }
  return (
    <button data-testid="listen-button" className={base + "border-mx-dim bg-mx-panel2 text-mx-green hover:border-mx-mid hover:text-mx-bright"} onClick={() => listen.setOn(true)}
      title="Listen mode: say “Wednesday”, then what you want; it's sent by itself and short replies are read aloud. Approvals stay click-only.">
      🎙 Listen
    </button>
  );
}
