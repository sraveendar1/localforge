// Checks listen mode's pure logic (src/listenMode.ts) with Node's own test runner:
//   node --experimental-strip-types --test scripts/check-listen.mjs
import test from "node:test";
import assert from "node:assert/strict";
import { parseHeard, isListenModeOn, speakable, approvalPrompt } from "../src/listenMode.ts";

test("switching listen mode on and off", () => {
  assert.equal(parseHeard("Listen mode on").kind, "on");
  assert.equal(parseHeard("okay, listen mode on please").kind, "on");
  assert.equal(parseHeard("hey wednesday listen mode off").kind, "off");
  assert.equal(parseHeard("stop listening").kind, "off");
  assert.ok(isListenModeOn("listen mode on") && !isListenModeOn("hey wednesday open safari"));
});

test("only phrases with the wake word are requests", () => {
  assert.deepEqual(parseHeard("Hey Wednesday, open Safari and search for pink cameras"), { kind: "command", text: "Open Safari and search for pink cameras" });
  assert.deepEqual(parseHeard("hey wensday scroll down"), { kind: "command", text: "Scroll down" });
  assert.equal(parseHeard("I was talking to my friend about Safari").kind, "ignore");
  assert.equal(parseHeard("Wednesday is my favourite day").kind, "ignore");
});

test("the wake word alone waits for the request", () => {
  assert.equal(parseHeard("Hey Wednesday.").kind, "wake");
  assert.deepEqual(parseHeard("add it to the cart", true), { kind: "command", text: "Add it to the cart" });
});

test("stop works by voice, approving doesn't", () => {
  assert.equal(parseHeard("hey wednesday stop").kind, "stop");
  assert.equal(parseHeard("hey wednesday, cancel that").kind, "stop");
  assert.equal(parseHeard("hey wednesday allow it").kind, "approve_by_voice");
  assert.equal(parseHeard("yes", true).kind, "approve_by_voice");
});

test("replies are shortened for speaking", () => {
  const reply = "I added it to the cart. The total is $79. Next I could check shipping.\n```py\nprint('x')\n```\nSee https://example.com";
  assert.equal(speakable(reply), "I added it to the cart. The total is $79.");
  assert.equal(speakable("**Done**: updated `app.py`. Then more. And more."), "Done: updated app.py. Then more.");
  assert.ok(speakable("word ".repeat(200)).length <= 301);
  assert.equal(speakable("```\nonly code\n```"), "");
  assert.match(approvalPrompt("Click button “Add to cart” in Safari"), /Click Allow once or Cancel/);
});
