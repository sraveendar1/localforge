// Listen mode: hands-free voice for Wednesday (asked for: "I will launch Wednesday and say listen mode on,
// and the key word is hey wednesday", then "just say Wednesday and not Hey Wednesday"; send automatically;
// speak short replies; approvals stay click-only).
// This file is the pure part -- what a heard phrase means and what gets read aloud -- kept apart from the
// microphone so it can be tested on its own (scripts/check-listen.mjs).

export type Heard =
  | { kind: "on" }                 // "listen mode on"
  | { kind: "off" }                // "listen mode off", "stop listening"
  | { kind: "stop" }               // "Wednesday, stop": stop the running task
  | { kind: "wake" }               // "Wednesday" alone: the request comes next
  | { kind: "command"; text: string }
  | { kind: "approve_by_voice" }   // "Wednesday, allow it": refused, review cards are click-only
  | { kind: "ignore" };

// Speech recognition often writes the name wrong; these all count.
const NAME = "(?:wednesday|wensday|wendsday|wednes day|whens day|when's day|wednesdays)";
// The wake word is the name at the START of a phrase ("Wednesday, open Safari"); "hey"/"ok" before it is
// fine. Anywhere else ("let's meet on Wednesday") it's ordinary talk and ignored.
const WAKE = new RegExp(`^(?:(?:hey|hi|hay|ok|okay|so|um|uh|and|oh|please)[\\s,.!]*){0,2}${NAME}\\b[\\s,.!:?]*`, "i");
const ON = /\blisten(?:ing)? mode on\b|\bstart listening\b|\bturn on listen(?:ing)? mode\b/i;
const OFF = /\blisten(?:ing)? mode off\b|\bstop listening\b|\bturn off listen(?:ing)? mode\b/i;
const STOP = /^(?:please\s+)?(?:stop|cancel|abort|halt|never ?mind)(?:\s+(?:it|that|now|the task))?[\s.!]*$/i;
const APPROVE = /^(?:please\s+)?(?:allow|approve|yes|okay|ok|go ahead|do it|confirm|accept)(?:\s+(?:it|that|once|the click))?[\s.!]*$/i;

/** What one finished phrase means. `awaiting`: the wake word was just said alone, so this phrase is the request. */
export function parseHeard(raw: string, awaiting = false): Heard {
  const text = (raw || "").replace(/\s+/g, " ").trim();
  if (!text) return { kind: "ignore" };
  if (OFF.test(text)) return { kind: "off" };
  if (ON.test(text)) return { kind: "on" };
  const wake = WAKE.exec(text);
  let request: string | null = null;
  if (wake) request = text.slice(wake.index + wake[0].length).trim();
  else if (awaiting) request = text;
  if (request === null) return { kind: "ignore" };  // talk without the wake word isn't for Wednesday
  if (!request) return { kind: "wake" };
  if (STOP.test(request)) return { kind: "stop" };
  if (APPROVE.test(request)) return { kind: "approve_by_voice" };
  return { kind: "command", text: request.charAt(0).toUpperCase() + request.slice(1) };
}

/** Whether a phrase only switches listen mode on (all that's listened for at launch, before it's on). */
export function isListenModeOn(raw: string): boolean {
  return parseHeard(raw).kind === "on";
}

const MAX_SPOKEN = 300;

/** The part of a reply worth reading aloud: no code, links or markdown, at most two sentences. */
export function speakable(text: string): string {
  let t = (text || "")
    .replace(/```[\s\S]*?(```|$)/g, " ")          // code blocks (an unfinished one too)
    .replace(/`[^`]*`/g, m => m.slice(1, -1).length <= 30 ? m.slice(1, -1) : " ")
    .replace(/\[([^\]]+)\]\([^)]+\)/g, "$1")        // [text](link) -> text
    .replace(/https?:\/\/\S+/g, " ")
    .replace(/^#+\s*/gm, "").replace(/\*\*|__|\*/g, "").replace(/[>|#]+/g, " ")
    .replace(/^\s*[-•]\s+/gm, "")
    .replace(/\s+/g, " ").trim();
  if (!t) return "";
  t = t.split(/(?<=[.!?])\s+/).slice(0, 2).join(" ");  // a sentence ends at . ! ? followed by a space (not "app.py")
  return t.length > MAX_SPOKEN ? t.slice(0, MAX_SPOKEN).replace(/\s+\S*$/, "") + "…" : t;
}

const MAX_RESULT_WORDS = 12;

/** What is read aloud after a spoken request: only the result, never the whole answer (asked for: "if I say
 *  play a song watermelon sugar high, it should just say playing song"). The planner is told to start a spoken
 *  reply with one short line (orchestrator.VOICE_NOTE); that line is read, and anything longer is replaced by a
 *  short pointer to the screen. */
export function spokenResult(text: string, kind: "answer" | "error" | "plan" = "answer"): string {
  if (kind === "plan") return "I've made a plan. Say Wednesday, go ahead, or check it on the screen.";
  const firstLine = (text || "").split(/\n/).map(l => l.trim()).find(l => l && !/^```/.test(l)) ?? "";
  const line = speakable(firstLine).split(/(?<=[.!?])\s+/)[0] ?? "";
  const words = line.split(/\s+/).filter(Boolean).length;
  if (words && words <= MAX_RESULT_WORDS) return line;
  return kind === "error" ? "That didn't work. The details are on the screen." : "Done. The details are on the screen.";
}

/** What is said when Wednesday needs a click (spoken only; the card itself is the only way to answer). */
export function approvalPrompt(title: string): string {
  return `I need your OK: ${speakable(title)}. Click Allow once or Cancel on the screen.`;
}

export const VOICE_APPROVAL_REFUSED = "For safety, approvals are click only. Click Allow once or Cancel on the screen.";
