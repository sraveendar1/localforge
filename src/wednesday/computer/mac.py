"""The macOS driver: Accessibility (ApplicationServices) to read controls and press buttons, Quartz events
for the pointer and keyboard, `screencapture` for pictures, `open` for apps, folders and addresses.

Needs two permissions for the Wednesday app (System Settings -> Privacy & Security): Accessibility (read
controls, send input) and Screen Recording (screenshots). The backend is started by Wednesday.app, so
macOS asks for -- and records -- them under Wednesday. Written against PyObjC; NOT run in the Linux
sandbox this was built in, so each call is defensive and anything unexpected becomes a DesktopError that
the controller reports instead of acting.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
from pathlib import Path

from wednesday.computer.base import Control, DesktopError, Driver, Window

SETTINGS = {
    "accessibility": "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
    "screen_recording": "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture",
}
# Accessibility roles worth listing (Opensky's set, plus text fields so "type into the search box" works).
ROLES = {
    "AXButton": "button", "AXLink": "link", "AXCheckBox": "checkbox", "AXTab": "tab", "AXRadioButton": "radio",
    "AXMenuItem": "menuitem", "AXMenuButton": "button", "AXPopUpButton": "popup", "AXSwitch": "switch",
    "AXTextField": "textfield", "AXSearchField": "searchfield", "AXTextArea": "textarea", "AXComboBox": "combobox",
}
PRESSABLE = {"AXButton", "AXLink", "AXCheckBox", "AXTab", "AXRadioButton", "AXMenuItem", "AXMenuButton", "AXPopUpButton", "AXSwitch"}
NEVER = {"AXSecureTextField"}  # password fields are never listed
MAX_NODES = 4000
MAX_DEPTH = 30

KEYCODES = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9, "b": 11, "q": 12, "w": 13,
    "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "=": 24, "9": 25,
    "7": 26, "-": 27, "8": 28, "0": 29, "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35, "return": 36,
    "l": 37, "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42, ",": 43, "/": 44, "n": 45, "m": 46, ".": 47,
    "tab": 48, "space": 49, "`": 50, "delete": 51, "escape": 53, "f1": 122, "f2": 120, "f3": 99, "f4": 118,
    "f5": 96, "f6": 97, "f7": 98, "f8": 100, "f9": 101, "f10": 109, "f11": 103, "f12": 111, "home": 115,
    "pageup": 116, "forwarddelete": 117, "end": 119, "pagedown": 121, "left": 123, "right": 124, "down": 125, "up": 126,
}
FLAGS = {"shift": 1 << 17, "control": 1 << 18, "option": 1 << 19, "cmd": 1 << 20}


def _own_pids() -> set[int]:
    """Wednesday and the processes that started it (the app, or a terminal): never 'the front window'."""
    pids = {os.getpid()}
    try:
        import psutil

        for parent in psutil.Process().parents():
            pids.add(parent.pid)
    except Exception:  # noqa: BLE001 - without psutil only this process is excluded
        pids.add(os.getppid())
    return pids


class MacDriver(Driver):
    platform = "macos"

    def __init__(self) -> None:
        try:
            import AppKit  # noqa: F401
            import ApplicationServices  # noqa: F401
            import Quartz  # noqa: F401
        except ImportError as exc:  # a build without PyObjC
            raise DesktopError(f"This build of Wednesday can't control the desktop ({exc}).") from exc
        self._own = _own_pids()
        self._last_input = 0.0

    # --- permissions -------------------------------------------------------------------------

    def permissions(self) -> dict[str, bool]:
        import ApplicationServices
        import Quartz

        screen = True
        try:
            screen = bool(Quartz.CGPreflightScreenCaptureAccess())
        except AttributeError:  # older macOS: no preflight, assume allowed
            pass
        return {"accessibility": bool(ApplicationServices.AXIsProcessTrusted()), "screen_recording": screen}

    def problem(self) -> str | None:
        perms = self.permissions()
        if not perms.get("accessibility"):
            return ("Wednesday isn't allowed to control this Mac yet. Open System Settings → Privacy & Security → "
                    "Accessibility, switch Wednesday on, then try again.")
        return None

    def request_permission(self, which: str) -> None:
        try:
            if which == "accessibility":
                import ApplicationServices

                ApplicationServices.AXIsProcessTrustedWithOptions({ApplicationServices.kAXTrustedCheckOptionPrompt: True})
            elif which == "screen_recording":
                import Quartz

                Quartz.CGRequestScreenCaptureAccess()
        except Exception:  # noqa: BLE001, S110 - the settings page below is the fallback
            pass
        if which in SETTINGS:
            subprocess.run(["open", SETTINGS[which]], check=False, stdin=subprocess.DEVNULL)

    # --- accessibility helpers ---------------------------------------------------------------

    @staticmethod
    def _attr(element, name: str):
        import ApplicationServices as AS

        try:
            err, value = AS.AXUIElementCopyAttributeValue(element, name, None)
        except Exception:  # noqa: BLE001
            return None
        return value if err == 0 else None

    @staticmethod
    def _point(value):
        import ApplicationServices as AS

        if value is None:
            return None
        if hasattr(value, "x"):
            return value
        for kind in (AS.kAXValueCGPointType, AS.kAXValueCGSizeType):
            try:
                ok, out = AS.AXValueGetValue(value, kind, None)
            except Exception:  # noqa: BLE001
                continue
            if ok:
                return out
        return None

    def _frame(self, element):
        pos, size = self._point(self._attr(element, "AXPosition")), self._point(self._attr(element, "AXSize"))
        if pos is None or size is None:
            return None
        width, height = getattr(size, "width", None), getattr(size, "height", None)
        if width is None:  # a CGSize read back through the point path
            width, height = size.x, size.y
        return float(pos.x), float(pos.y), float(width), float(height)

    # --- looking -----------------------------------------------------------------------------

    def front_window(self) -> Window | None:
        import ApplicationServices as AS
        import Quartz

        infos = Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements, Quartz.kCGNullWindowID) or []
        for info in infos:  # front to back
            if info.get("kCGWindowLayer", 1) != 0:
                continue
            pid = int(info.get("kCGWindowOwnerPID", 0))
            if pid in self._own:
                continue
            app_name = str(info.get("kCGWindowOwnerName") or "")
            app = AS.AXUIElementCreateApplication(pid)
            element = self._attr(app, "AXFocusedWindow") or self._attr(app, "AXMainWindow")
            if element is None:
                continue
            frame = self._frame(element)
            if frame is None:
                continue
            title = str(self._attr(element, "AXTitle") or "")
            return Window(app_name, pid, title, *frame)
        return None

    def activate(self, window: Window) -> None:
        import AppKit

        app = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(window.pid)
        if app is None:
            raise DesktopError(f"{window.app} isn't running any more.")
        app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)

    def _window_element(self, window: Window):
        import ApplicationServices as AS

        app = AS.AXUIElementCreateApplication(window.pid)
        for element in (self._attr(app, "AXFocusedWindow"), self._attr(app, "AXMainWindow"), *(self._attr(app, "AXWindows") or [])):
            if element is not None and str(self._attr(element, "AXTitle") or "") == window.title:
                return element
        return None

    def controls(self, window: Window) -> list[Control]:
        root = self._window_element(window)
        if root is None:
            return []
        found: list[Control] = []
        queue, seen = [(root, 0)], 0
        while queue and seen < MAX_NODES:
            element, depth = queue.pop(0)
            seen += 1
            role = str(self._attr(element, "AXRole") or "")
            if role in NEVER:
                continue
            if role in ROLES:
                name = ""
                for attr in ("AXTitle", "AXDescription", "AXPlaceholderValue", "AXHelp"):  # never AXValue
                    text = self._attr(element, attr)
                    if text:
                        name = " ".join(str(text).split())[:80]
                        break
                frame = self._frame(element)
                if name and frame and frame[2] > 1 and frame[3] > 1:
                    found.append(Control(ROLES[role], name, *frame, ref=element, pressable=role in PRESSABLE))
            if depth < MAX_DEPTH:
                queue.extend((child, depth + 1) for child in (self._attr(element, "AXChildren") or []))
        return found

    def press(self, control: Control) -> bool:
        import ApplicationServices as AS

        if control.ref is None:
            return False
        try:
            ok = AS.AXUIElementPerformAction(control.ref, "AXPress") == 0
        except Exception:  # noqa: BLE001
            return False
        self._last_input = time.monotonic()
        return ok

    # --- input -------------------------------------------------------------------------------

    def pointer(self) -> tuple[float, float]:
        import Quartz

        loc = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
        return float(loc.x), float(loc.y)

    def _post(self, event) -> None:
        import Quartz

        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)
        self._last_input = time.monotonic()

    def move(self, x: float, y: float) -> None:
        import Quartz

        self._post(Quartz.CGEventCreateMouseEvent(None, Quartz.kCGEventMouseMoved, (x, y), Quartz.kCGMouseButtonLeft))

    def click(self, x: float, y: float) -> None:
        import Quartz

        self.move(x, y)
        time.sleep(0.05)
        for kind in (Quartz.kCGEventLeftMouseDown, Quartz.kCGEventLeftMouseUp):
            self._post(Quartz.CGEventCreateMouseEvent(None, kind, (x, y), Quartz.kCGMouseButtonLeft))
            time.sleep(0.03)

    def scroll(self, dx: int, dy: int) -> None:
        import Quartz

        self._post(Quartz.CGEventCreateScrollWheelEvent(None, Quartz.kCGScrollEventUnitLine, 2, int(dy), int(dx)))

    def type_text(self, text: str) -> None:
        import Quartz

        for start in range(0, len(text), 16):
            chunk = text[start:start + 16]
            length = len(chunk.encode("utf-16-le")) // 2
            for down in (True, False):
                event = Quartz.CGEventCreateKeyboardEvent(None, 0, down)
                Quartz.CGEventKeyboardSetUnicodeString(event, length, chunk)
                self._post(event)
            time.sleep(0.02)

    def keys(self, combo: list[str]) -> None:
        import Quartz

        *mods, key = combo
        if key not in KEYCODES:
            raise DesktopError(f"Wednesday doesn't know the key “{key}”.")
        flags = 0
        for mod in mods:
            flags |= FLAGS[mod]
        for down in (True, False):
            event = Quartz.CGEventCreateKeyboardEvent(None, KEYCODES[key], down)
            Quartz.CGEventSetFlags(event, flags)
            self._post(event)
            time.sleep(0.02)

    def user_typing(self) -> bool:
        import Quartz

        if time.monotonic() - self._last_input < 1.0:
            return False  # Wednesday's own keystrokes are still the latest
        try:
            idle = Quartz.CGEventSourceSecondsSinceLastEventType(Quartz.kCGEventSourceStateHIDSystemState, Quartz.kCGEventKeyDown)
        except Exception:  # noqa: BLE001
            return False
        return idle < 0.5

    def capture(self, region=None) -> bytes:
        with tempfile.TemporaryDirectory(prefix="wednesday-capture-") as tmp:
            path = Path(tmp) / "shot.png"
            cmd = ["screencapture", "-x", "-t", "png"]
            if region:
                x, y, w, h = (int(round(v)) for v in region)
                cmd += ["-R", f"{x},{y},{max(w, 1)},{max(h, 1)}"]
            subprocess.run(cmd + [str(path)], check=False, stdin=subprocess.DEVNULL, capture_output=True, timeout=15)
            if not path.exists():
                raise DesktopError("No screenshot: allow Wednesday in System Settings → Privacy & Security → Screen Recording.")
            return path.read_bytes()

    def open_app(self, name: str) -> None:
        result = subprocess.run(["open", "-a", name], check=False, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
        if result.returncode != 0:
            raise DesktopError(f"There's no app called “{name}” on this Mac (or it couldn't be opened).")
        time.sleep(1.0)

    def open_location(self, target: str) -> None:
        result = subprocess.run(["open", target], check=False, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
        if result.returncode != 0:
            raise DesktopError(f"Couldn't open {target}: {(result.stderr or '').strip()[:200]}")
        time.sleep(1.0)
