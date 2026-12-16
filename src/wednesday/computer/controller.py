"""Wednesday working the desktop, with Opensky's safety rules (its AGENTS.md "Desktop control" and
SECURITY.md "Active window controls"), ported rather than copied:

1. Every click, typed text, non-navigation key combination and opened file is reviewed by a person
   (approvals kind "desktop_input": never skipped, not even in GodMode). Looking, opening an app or a
   folder, scrolling, pointing and navigation keys aren't.
2. Recheck right before acting: after the review the target app is brought back to the front and its
   window must be the one that was reviewed, and a clicked control must still be where it was.
3. No automatic retries of an input. After an input with no visible effect, the planner is told to look
   again; nothing is pressed twice.
4. The user is in charge: Stop (STOP) ends it before the next input, and moving the pointer away from
   where Wednesday left it, or typing, counts as taking over and cancels the step.
5. Look before acting: a control is named by its number from the last look (or its exact name in the
   front window); an ambiguous name is refused, never guessed. The numbered list belongs to one window
   and expires after MAP_SECONDS.

Every method returns text for the planner and never raises; nothing here sends screen text to a shell.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Callable

from wednesday import approvals
from wednesday.computer.base import Control, DesktopError, Driver, Window

STOP = threading.Event()  # set by Stop in the app or the terminal; cleared when a new task starts
MAP_SECONDS = 120  # a numbered list from a look is used for at most this long
TAKEOVER_POINTS = 6.0  # the pointer moved farther than this from where Wednesday left it: the user took over
MAX_CONTROLS = 80  # how many controls a look lists
MAX_TEXT = 2000  # characters typed in one step
EFFECT_WAIT = (0.4, 0.8)  # seconds to wait before comparing the screen after an input, then once more
PREVIEW_MARGIN = 80

# Keys that only move around (Opensky's "safe navigation keys"): pressed without a review.
NAVIGATION_KEYS = {"up", "down", "left", "right", "pageup", "pagedown", "home", "end", "tab", "escape", "space"}
MODIFIERS = {"cmd", "shift", "option", "control"}
_ALIASES = {"command": "cmd", "⌘": "cmd", "alt": "option", "opt": "option", "ctrl": "control", "esc": "escape",
            "enter": "return", "page_up": "pageup", "page_down": "pagedown", "backspace": "delete", "del": "delete"}

Approver = Callable[[str, str, str], bool]


class Paused(Exception):
    """Stop now and tell the planner why (the user took over, the window changed...)."""


class Controller:
    def __init__(self, driver: Driver, approver: Approver | None = None, scratch: Path | None = None,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        self.driver = driver
        self.approver = approver or (lambda kind, title, detail: False)
        self.scratch = scratch
        self.clock, self.sleep = clock, sleep
        self._window: Window | None = None  # the window the last look described
        self._numbered: list[Control] = []
        self._looked_at = 0.0
        self._pointer: tuple[float, float] | None = None  # where Wednesday last saw or put the pointer

    # --- looking -------------------------------------------------------------------------------

    def look(self, screenshot: bool = False) -> str:
        def act():
            window = self._front()
            controls = self.driver.controls(window)[:MAX_CONTROLS]
            self._window, self._numbered, self._looked_at = window, controls, self.clock()
            self._pointer = self.driver.pointer()
            lines = [f"Front window: {window.app} — “{window.title or 'untitled'}”."]
            if controls:
                lines.append("Controls (use the number to point, click or type into one):")
                lines += [f"{i}. {c.role} “{c.name}”" for i, c in enumerate(controls, 1)]
            else:
                lines.append("No controls could be read in this window (it may draw its own interface); "
                             "a screenshot shows what's there.")
            if screenshot:
                lines.append(self._save_screenshot())
            return "\n".join(lines)

        return self._run("look", act)

    def _save_screenshot(self) -> str:
        png = self.driver.capture(None)
        if self.scratch is None:
            return "(A screenshot was taken but there is no scratchpad to keep it in.)"
        folder = self.scratch / "screenshots"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"screen-{int(time.time() * 1000)}.png"
        path.write_bytes(png)
        return f"Screenshot saved: scratchpad/screenshots/{path.name}"

    # --- acting without a review ---------------------------------------------------------------

    def open(self, target: str) -> str:
        target = (target or "").strip()

        def act():
            if not target:
                raise Paused("Say what to open: an app's name, a folder, or an https:// address.")
            if target.lower().startswith(("http://", "https://")):
                self.driver.open_location(target)
                return f"Opened {target} in the default browser. Look before the next step."
            path = Path(target).expanduser()
            if path.is_absolute() and path.exists():
                if path.is_dir() and path.suffix.lower() != ".app":
                    self.driver.open_location(str(path))
                    return f"Opened the folder {path}. Look before the next step."
                # A file can be a script or an installer: opening one is reviewed like a click.
                if not self._review(f"Open “{path.name}”", f"Open the file {path} in its default app.", None):
                    return "Not opened: you declined."
                self.driver.open_location(str(path))
                return f"Opened {path}. Look before the next step."
            self.driver.open_app(target)
            return f"Opened {target}. Look before the next step."

        return self._run("open", act)

    def scroll(self, direction: str = "down", amount: int = 5) -> str:
        direction = (direction or "down").lower()
        if direction not in ("up", "down", "left", "right"):
            return "desktop_scroll needs a direction: up, down, left or right."
        amount = max(1, min(int(amount or 5), 25))

        def act():
            window = self._ready_window()
            self._check(window)
            self._bring(window)
            # A scroll goes to the window under the pointer: put it over the window's middle first.
            x, y = window.x + window.width / 2, window.y + window.height / 2
            self.driver.move(x, y)
            self._pointer = (x, y)
            dx, dy = {"up": (0, amount), "down": (0, -amount), "left": (amount, 0), "right": (-amount, 0)}[direction]
            self.driver.scroll(dx, dy)
            self._numbered = []  # positions changed: look again before choosing by number
            return f"Scrolled {direction} in {window.app}. Look again before choosing a control."

        return self._run("scroll", act)

    def point(self, target: str) -> str:
        def act():
            window = self._ready_window()
            control = self._resolve(target, window)
            self._check(window)
            x, y = control.center
            self.driver.move(x, y)
            self._pointer = (x, y)
            return f"The pointer is on {control.role} “{control.name}” in {window.app}."

        return self._run("point", act)

    # --- input: always reviewed ----------------------------------------------------------------

    def click(self, target: str) -> str:
        def act():
            window = self._ready_window()
            control = self._resolve(target, window)
            what = f"{control.role} “{control.name}”"
            region = self._around(control)
            before = self.driver.capture(region)
            if not self._review(f"Click {what} in {window.app}",
                                f"App: {window.app} — “{window.title}”\nClick: {what}\n"
                                "Wednesday will bring this window to the front, check the button is still there, "
                                "then click it once.", before):
                return f"Not clicked: you declined clicking {what}."
            self._recheck(window, control)
            if not (control.pressable and self.driver.press(control)):
                x, y = control.center
                self.driver.click(x, y)
                self._pointer = (x, y)
            self._numbered = []
            return self._effect(f"Clicked {what} in {window.app}.", region, before)

        return self._run("click", act)

    def type_text(self, text: str, target: str | None = None) -> str:
        text = text or ""
        if not text:
            return "desktop_type needs the text to type."
        if len(text) > MAX_TEXT:
            return f"That's {len(text)} characters; type at most {MAX_TEXT} in one step."

        def act():
            window = self._ready_window()
            control = self._resolve(target, window) if target else None
            where = f"into {control.role} “{control.name}”" if control else "where the cursor is"
            region = self._around(control) if control else None
            before = self.driver.capture(region)
            shown = text if len(text) <= 400 else text[:400] + f"… ({len(text)} characters)"
            if not self._review(f"Type in {window.app}", f"App: {window.app} — “{window.title}”\nType {where}:\n{shown}", before):
                return "Not typed: you declined."
            self._recheck(window, control)
            if control is not None:
                if not (control.pressable and self.driver.press(control)):
                    self.driver.click(*control.center)
                    self._pointer = control.center
            self.driver.type_text(text)
            return self._effect(f"Typed {len(text)} characters {where} in {window.app}.", region, before)

        return self._run("type", act)

    def press_keys(self, keys: str) -> str:
        combo = parse_keys(keys)
        if not combo:
            return f"Couldn't read the keys {keys!r}; write them like cmd+l, return or shift+tab."

        def act():
            window = self._ready_window()
            label = "+".join(combo)
            needs_review = not (len(combo) == 1 and combo[0] in NAVIGATION_KEYS)
            before = self.driver.capture(None)
            if needs_review and not self._review(f"Press {label} in {window.app}",
                                                 f"App: {window.app} — “{window.title}”\nKeys: {label}", None):
                return f"Not pressed: you declined {label}."
            if needs_review:
                self._recheck(window, None)
            else:
                self._check(window)
                self._bring(window)
            self.driver.keys(combo)
            self._numbered = []
            return self._effect(f"Pressed {label} in {window.app}.", None, before)

        return self._run("keys", act)

    # --- the rules -----------------------------------------------------------------------------

    def _run(self, name: str, act: Callable[[], str]) -> str:
        try:
            if STOP.is_set():
                raise Paused("Stopped: you pressed Stop. Nothing more was done on the desktop.")
            problem = self.driver.problem()
            if problem:
                raise Paused(problem)
            return act()
        except Paused as exc:
            self._numbered = []
            return f"Desktop {name} didn't happen: {exc}"
        except DesktopError as exc:
            return f"Desktop {name} failed: {exc}"
        except Exception as exc:  # noqa: BLE001 - a driver failure is reported, never raised into the task
            return f"Desktop {name} failed: {type(exc).__name__}: {exc}"

    def _front(self) -> Window:
        window = self.driver.front_window()
        if window is None:
            raise Paused("There is no app window open to work in.")
        return window

    def _ready_window(self) -> Window:
        """The window to act in: the one the last look described, if it's still in front."""
        window = self._front()
        if self._window is not None and not window.same_as(self._window) and self._numbered:
            self._numbered = []  # a different window: the old numbers mean nothing here
        return window

    def _resolve(self, target: str | None, window: Window) -> Control:
        target = str(target or "").strip().lstrip("#")
        if not target:
            raise Paused("Say which control: its number from desktop_look, or its exact name.")
        if target.isdigit():
            fresh = self._numbered and self._window is not None and window.same_as(self._window) \
                and self.clock() - self._looked_at <= MAP_SECONDS
            if not fresh:
                raise Paused("The numbers from the last look no longer apply (the window changed, something was "
                             "clicked, or it's been a while). Use desktop_look again.")
            n = int(target)
            if not 1 <= n <= len(self._numbered):
                raise Paused(f"There is no control {n}; the last look listed {len(self._numbered)}.")
            return self._numbered[n - 1]
        matches = [c for c in self.driver.controls(window) if c.name.strip().lower() == target.lower()]
        if not matches:
            raise Paused(f"No control named “{target}” in {window.app}. Use desktop_look to see what's there.")
        if len(matches) > 1:
            raise Paused(f"{len(matches)} controls are named “{target}”; use desktop_look and pick one by number.")
        return matches[0]

    def _check(self, window: Window) -> None:
        """Before any step: not stopped, the user isn't using the mouse or keyboard."""
        if STOP.is_set():
            raise Paused("Stopped: you pressed Stop.")
        if self.driver.user_typing():
            raise Paused("You're typing, so Wednesday stepped back. Ask again when you're ready.")
        if self._pointer is not None:
            x, y = self.driver.pointer()
            if abs(x - self._pointer[0]) > TAKEOVER_POINTS or abs(y - self._pointer[1]) > TAKEOVER_POINTS:
                self._pointer = (x, y)
                raise Paused("You moved the pointer, so Wednesday stepped back. Ask again when you're ready.")

    def _bring(self, window: Window) -> None:
        """Bring the window back to the front (Wednesday's own window is in front while you type to it)."""
        self.driver.activate(window)
        self.sleep(0.25)
        if not window.same_as(self.driver.front_window()):
            raise Paused(f"The {window.app} window couldn't be brought to the front, so nothing was done.")

    def _recheck(self, window: Window, control: Control | None) -> None:
        """After the review: bring the reviewed window back, and make sure it (and the control) still are
        what was reviewed. Any doubt stops the step: nothing is clicked or typed somewhere else."""
        if STOP.is_set():
            raise Paused("Stopped: you pressed Stop.")
        self.driver.activate(window)
        self.sleep(0.25)
        now = self.driver.front_window()
        if not window.same_as(now):
            raise Paused(f"The {window.app} window changed or isn't in front any more, so nothing was done.")
        if control is not None:
            current = [c for c in self.driver.controls(now) if c.same_place(control)]
            if len(current) != 1:
                raise Paused(f"{control.role} “{control.name}” moved or disappeared, so it wasn't touched. Look again.")
        self._pointer = self.driver.pointer()  # clicking Allow moved the pointer: measure from here
        self._check(now)

    def _review(self, title: str, detail: str, preview: bytes | None) -> bool:
        approvals.attach_preview(preview)
        try:
            return bool(self.approver("desktop_input", title, detail))
        finally:
            approvals.take_preview()

    def _around(self, control: Control | None):
        if control is None:
            return None
        m = PREVIEW_MARGIN
        return (max(0.0, control.x - m), max(0.0, control.y - m), control.width + 2 * m, control.height + 2 * m)

    def _effect(self, done: str, region, before: bytes) -> str:
        """Did the screen respond? Two samples; no change means the planner looks before going on."""
        for wait in EFFECT_WAIT:
            self.sleep(wait)
            if self.driver.capture(region) != before:
                return done + " The screen changed. Look again before the next step."
        return (done + " No visible change followed, so it may not have worked (or it worked somewhere you "
                "can't see). Don't repeat it: look again and decide.")


def parse_keys(keys: str) -> list[str]:
    """"Cmd+Shift+T" -> ["cmd", "shift", "t"]. Modifiers first, one ordinary key last."""
    parts = [p.strip().lower() for p in str(keys or "").replace(" ", "").split("+") if p.strip()]
    parts = [_ALIASES.get(p, p) for p in parts]
    if not parts or any(not p for p in parts):
        return []
    mods, rest = [p for p in parts if p in MODIFIERS], [p for p in parts if p not in MODIFIERS]
    if len(rest) != 1:
        return []
    return sorted(set(mods), key=["control", "option", "shift", "cmd"].index) + rest
