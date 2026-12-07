import { useEffect, useRef, useState } from "react";

// Voice input for the message box: press the mic, speak, and the words land in the box (still
// editable, never sent by themselves). It uses the web view's built-in speech recognition, so it
// works where the platform provides one (macOS/Safari-based and Chromium-based web views) and says
// so plainly where it doesn't. The macOS permission strings live in src-tauri/Info.plist.

type Recognition = {
  lang: string; continuous: boolean; interimResults: boolean;
  start(): void; stop(): void; abort(): void;
  onresult: ((e: any) => void) | null; onerror: ((e: any) => void) | null; onend: (() => void) | null;
};

export function speechSupported(): boolean {
  const w = window as any;
  return !!(w.SpeechRecognition || w.webkitSpeechRecognition);
}

// What went wrong, in words, and exactly what to do about it. The web view reports a short code
// ("not-allowed", "service-not-allowed", ...); on macOS two different switches sit behind them (the
// microphone, and the speech recognizer that turns sound into words), so the microphone is checked
// on its own first to tell them apart.
type Problem = { title: string; steps: string; code?: string };

const MAC = typeof navigator !== "undefined" && /Mac/i.test(navigator.platform || navigator.userAgent);
const DICTATION_TIP = MAC ? " Meanwhile you can dictate with macOS itself: press the Fn key twice." : "";

const MIC_BLOCKED: Problem = {
  title: "LocalForge isn't allowed to use the microphone.",
  steps: MAC
    ? "Open System Settings → Privacy & Security → Microphone, switch LocalForge on, then quit and reopen LocalForge (macOS applies it after a restart)."
    : "Allow the microphone for LocalForge in your system's privacy settings, then reopen the app.",
};
const MESSAGES: { [code: string]: Problem } = {
  "not-allowed": {
    title: "Speech recognition isn't allowed for LocalForge.",
    steps: MAC
      ? "Open System Settings → Privacy & Security → Speech Recognition and switch LocalForge on. Also check System Settings → Keyboard → Dictation is On. Then quit and reopen LocalForge."
      : "Allow speech recognition for LocalForge in your system's privacy settings, then reopen the app.",
  },
  "service-not-allowed": {
    title: "The system's speech service is switched off.",
    steps: MAC
      ? "Turn on System Settings → Keyboard → Dictation (and Siri & Spotlight if it asks), then quit and reopen LocalForge."
      : "Turn on your system's speech or dictation service, then try again.",
  },
  "no-speech": { title: "I didn't hear anything.", steps: "Click the microphone again and start speaking right away, a little closer to the microphone." },
  "audio-capture": { title: "No microphone was found.", steps: MAC ? "Check System Settings → Sound → Input shows a microphone, then try again." : "Plug in or enable a microphone, then try again." },
  network: { title: "The speech service couldn't be reached.", steps: "Voice input sends your voice to your system's speech service, which needs an internet connection. Check your connection and try again." },
  "language-not-supported": { title: "Your language isn't supported for voice input here.", steps: "Switch the system language or dictation language to one that supports it, or type instead." },
};
const unknown = (code: string): Problem => ({
  title: "Voice input stopped unexpectedly.",
  steps: "Try again. If it keeps happening, restart LocalForge." + DICTATION_TIP,
  code,
});

const MAX_RECORD_MS = 120_000;
const RECORD_TYPES = ["audio/webm;codecs=opus", "audio/webm", "audio/mp4", "audio/ogg;codecs=opus", "audio/ogg"];
// Speech-service failures where recording the audio and transcribing it in the backend is the way on.
const FALL_BACK_ON = new Set(["service-not-allowed", "not-allowed", "network", "language-not-supported"]);

function toBase64(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(",")[1] ?? "");
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(blob);
  });
}

type Transcript = { id: number; ok: boolean; text: string; message: string } | null;

function micProblem(err: any): Problem {
  const name = String(err?.name ?? "");
  return name === "NotFoundError" ? MESSAGES["audio-capture"] : name === "NotAllowedError" || name === "SecurityError" ? { ...MIC_BLOCKED, code: name } : unknown(name || "microphone");
}

const clock = (ms: number) => { const s = Math.floor(ms / 1000); return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`; };

// One click starts, the next click stops -- nothing else ends it except the two-minute cap. While it
// runs, the microphone is recorded the whole time and, where the web view has speech recognition, the
// words also appear live. Speech recognition on its own can't be trusted to keep going (WebKit ends it
// after a pause, or never says anything at all), so it is restarted whenever it ends on its own, and
// if it produced no words by the time you click stop, the recording is turned into text by the backend.
export function VoiceButton({ value, onChange, send, transcript, disabled }: {
  value: string; onChange: (text: string) => void; send?: (obj: object) => void; transcript?: Transcript; disabled?: boolean;
}) {
  const [active, setActive] = useState(false);
  const [starting, setStarting] = useState(false);
  const [transcribing, setTranscribing] = useState(false);
  const [elapsed, setElapsed] = useState(0);
  const [level, setLevel] = useState(0);
  const [problem, setProblem] = useState<Problem | null>(null);
  const valueRef = useRef(value);
  valueRef.current = value;
  const session = useRef<{
    on: boolean; stream: MediaStream; recorder: MediaRecorder | null; chunks: Blob[]; mime: string;
    rec: Recognition | null; recDead: boolean; quickEnds: number; base: string; committed: string; heard: boolean;
    began: number; tick?: number; cap?: number; raf?: number; audio?: AudioContext;
  } | null>(null);
  const requestId = useRef(0);

  useEffect(() => () => teardown(), []);

  // The backend's answer to a recording: the words go in the box, or the reason they couldn't.
  useEffect(() => {
    if (!transcript || transcript.id !== requestId.current || !transcribing) return;
    setTranscribing(false);
    if (transcript.ok) {
      const cur = valueRef.current;
      onChange((cur && !/\s$/.test(cur) ? cur + " " : cur) + transcript.text);
    } else {
      setProblem({ title: "I couldn't turn that recording into text.", steps: transcript.message + DICTATION_TIP });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [transcript]);

  function teardown() {
    const s = session.current;
    if (!s) return;
    s.on = false;
    window.clearInterval(s.tick); window.clearTimeout(s.cap); cancelAnimationFrame(s.raf ?? 0);
    try { s.rec?.abort(); } catch { /* already over */ }
    try { if (s.recorder && s.recorder.state !== "inactive") s.recorder.stop(); } catch { /* already over */ }
    s.stream.getTracks().forEach(t => t.stop());
    s.audio?.close().catch(() => {});
    session.current = null;
  }

  function start() {
    setProblem(null);
    const md = navigator.mediaDevices;
    const w = window as any;
    const Ctor = w.SpeechRecognition || w.webkitSpeechRecognition;
    const canRecord = !!send && typeof MediaRecorder !== "undefined";
    if (!md?.getUserMedia) {
      if (Ctor) return begin(null, Ctor);  // no microphone API, but speech recognition opens its own
      return setProblem({ title: "Voice input isn't available in this window.", steps: "This window can't use the microphone. Type your message" + (MAC ? ", or dictate with macOS itself: press the Fn key twice." : ".") });
    }
    if (!Ctor && !canRecord) return setProblem({ title: "Voice input isn't available in this window.", steps: "This window can't record audio. Type your message" + (MAC ? ", or dictate with macOS itself: press the Fn key twice." : ".") });
    setStarting(true);
    md.getUserMedia({ audio: true }).then(stream => { setStarting(false); begin(stream, Ctor); }, err => { setStarting(false); setProblem(micProblem(err)); });
  }

  function begin(stream: MediaStream | null, Ctor: (new () => Recognition) | undefined) {
    const cur = valueRef.current;
    const s = {
      on: true, stream: stream ?? new MediaStream(), recorder: null as MediaRecorder | null, chunks: [] as Blob[], mime: "",
      rec: null as Recognition | null, recDead: !Ctor, quickEnds: 0, base: cur && !/\s$/.test(cur) ? cur + " " : cur, committed: "", heard: false,
      began: Date.now(), tick: undefined as number | undefined, cap: undefined as number | undefined, raf: undefined as number | undefined, audio: undefined as AudioContext | undefined,
    };
    session.current = s;
    if (stream && send && typeof MediaRecorder !== "undefined") {
      try {
        const type = RECORD_TYPES.find(t => MediaRecorder.isTypeSupported?.(t)) ?? "";
        const r = type ? new MediaRecorder(stream, { mimeType: type }) : new MediaRecorder(stream);
        r.ondataavailable = e => { if (e.data.size) s.chunks.push(e.data); };
        s.mime = r.mimeType || type || "audio/webm";
        r.start(1000);
        s.recorder = r;
      } catch { /* speech recognition alone, if there is one */ }
      try {  // a small level meter, so you can see it hears you
        const AC = (window as any).AudioContext || (window as any).webkitAudioContext;
        if (AC) {
          const audio: AudioContext = new AC();
          const analyser = audio.createAnalyser();
          analyser.fftSize = 512;
          audio.createMediaStreamSource(stream).connect(analyser);
          const buf = new Uint8Array(analyser.fftSize);
          const loop = () => {
            if (!s.on) return;
            analyser.getByteTimeDomainData(buf);
            let peak = 0;
            for (const v of buf) peak = Math.max(peak, Math.abs(v - 128));
            setLevel(Math.min(1, peak / 64));
            s.raf = requestAnimationFrame(loop);
          };
          s.audio = audio;
          loop();
        }
      } catch { /* no meter, no harm */ }
    }
    if (Ctor) listen(s, Ctor);
    if (!s.recorder && s.recDead) { teardown(); return setProblem({ title: "Voice input couldn't start.", steps: "Wait a second and click the microphone again." + DICTATION_TIP }); }
    setElapsed(0);
    s.tick = window.setInterval(() => setElapsed(Date.now() - s.began), 250);
    s.cap = window.setTimeout(() => finish(), MAX_RECORD_MS);
    setActive(true);
  }

  function listen(s: NonNullable<typeof session.current>, Ctor: new () => Recognition) {
    const r: Recognition = new Ctor();
    r.lang = navigator.language || "en-US";
    r.continuous = true;
    r.interimResults = true;
    let finals = "";
    const startedAt = Date.now();
    r.onresult = e => {
      if (session.current !== s) return;
      let fin = "", interim = "";
      for (let i = 0; i < e.results.length; i++) {
        if (e.results[i].isFinal) fin += e.results[i][0].transcript; else interim += e.results[i][0].transcript;
      }
      finals = fin;
      const text = (s.committed + fin + interim).trimStart();
      if (text) s.heard = true;
      onChange(s.base + text);
    };
    r.onerror = e => {
      if (e.error === "aborted" || e.error === "no-speech") return;  // a pause: onend restarts it
      if (!s.recorder) {  // nothing else is listening: say what went wrong
        teardown(); setActive(false);
        if (FALL_BACK_ON.has(e.error) && send) return setProblem({ title: "The system's speech service refused, and recording isn't available here.", steps: (MESSAGES[e.error]?.steps ?? "") + DICTATION_TIP });
        return setProblem(MESSAGES[e.error] ? { ...MESSAGES[e.error], code: e.error } : unknown(String(e.error)));
      }
      s.recDead = true;  // the recording carries on and is transcribed when you stop
    };
    r.onend = () => {
      s.committed += finals; finals = "";
      // A recognizer that ends straight away, again and again, isn't working: stop restarting it.
      s.quickEnds = Date.now() - startedAt < 1500 ? s.quickEnds + 1 : 0;
      if (s.quickEnds >= 3) s.recDead = true;
      if (s.on && session.current === s && !s.recDead) {
        try { listen(s, Ctor); } catch { s.recDead = true; }  // it ended by itself: keep listening until the click
      }
    };
    s.rec = r;
    try { r.start(); } catch { s.recDead = true; }
  }

  function finish() {
    const s = session.current;
    if (!s) return;
    s.on = false;
    setActive(false);
    window.clearInterval(s.tick); window.clearTimeout(s.cap);
    try { s.rec?.stop(); } catch { /* already over */ }
    const recorder = s.recorder;
    const done = () => {
      const chunks = s.chunks, mime = s.mime;
      teardown();
      if (s.heard) return;  // the words are already in the box
      const blob = new Blob(chunks, { type: mime });
      if (!recorder || !blob.size) return setProblem({ title: "I didn't hear anything.", steps: "Click the microphone, speak, then click it again to stop." + DICTATION_TIP });
      requestId.current += 1;
      setTranscribing(true);
      toBase64(blob).then(data => send?.({ type: "transcribe_audio", id: requestId.current, mime: blob.type, data }), () => {
        setTranscribing(false);
        setProblem({ title: "The recording couldn't be read.", steps: "Try again." });
      });
    };
    // Give speech recognition a moment to deliver its last words before deciding whether the
    // recording is needed.
    const settle = () => window.setTimeout(done, s.heard || s.recDead ? 0 : 700);
    if (recorder && recorder.state !== "inactive") { recorder.onstop = settle; recorder.stop(); } else settle();
  }

  const on = active || starting;
  return (
    <div className="relative flex items-end gap-1.5 self-end">
      {active && (
        <div data-testid="voice-recording" className="flex items-center gap-1.5 rounded-sm border border-mx-red/60 bg-mx-panel2 px-2 py-2 text-[11px] text-mx-red" title="Recording. Click ■ to stop.">
          <span className="h-2 w-2 animate-pulse rounded-full bg-mx-red" />
          <span className="tabular-nums" data-testid="voice-clock">{clock(elapsed)}</span>
          <span className="relative h-1.5 w-10 overflow-hidden rounded-sm bg-mx-dim" aria-hidden>
            <span className="absolute inset-y-0 left-0 bg-mx-red transition-[width] duration-75" style={{ width: `${Math.round(level * 100)}%` }} />
          </span>
        </div>
      )}
      <button
        type="button"
        data-testid="voice-button"
        aria-pressed={on}
        aria-label={on ? "Stop recording" : "Start voice input"}
        title={transcribing ? "Turning your recording into text…" : starting ? "Opening the microphone…" : active ? "Recording… click to stop" : "Click to record, click again to stop"}
        disabled={(disabled && !active) || transcribing || starting}
        onClick={() => (active ? finish() : start())}
        className={"rounded-sm border px-3 py-2 text-sm disabled:border-mx-dim disabled:text-mx-muted " + (on ? "border-mx-red text-mx-red" : "border-mx-dim bg-mx-panel2 text-mx-mid hover:border-mx-mid hover:text-mx-bright")}
      >
        {transcribing ? "…" : on ? "■" : "🎤"}
      </button>
      {problem && (
        <div role="alert" data-testid="voice-problem" className="absolute bottom-full left-0 z-20 mb-1 w-80 rounded-sm border border-mx-amber bg-mx-bg p-2 text-[11px]">
          <div className="font-semibold text-mx-amber" data-testid="voice-problem-title">{problem.title}</div>
          <div className="mt-1 text-mx-mid" data-testid="voice-problem-steps">{problem.steps}</div>
          {problem.code && <div className="mt-1 text-[10px] text-mx-muted">Reason code: {problem.code}</div>}
          <div className="mt-1.5 flex gap-3">
            <button type="button" className="text-mx-green underline hover:text-mx-bright" data-testid="voice-retry" onClick={() => { setProblem(null); start(); }}>Try again</button>
            <button type="button" className="text-mx-muted underline hover:text-mx-bright" onClick={() => setProblem(null)}>Close</button>
          </div>
        </div>
      )}
    </div>
  );
}
