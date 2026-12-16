"""What a platform must provide for Wednesday to work its desktop: look (the front window, its controls,
a screenshot) and act (open, point, scroll, click, type, keys). Drivers do only that; every safety rule
lives in controller.py, so each platform gets the same rules.

Data rules every driver keeps (Opensky's, see its SECURITY.md "Active window controls"):
- a control's name, role and frame only -- never a field's value, never a password field;
- screenshots only when asked for, never a continuous capture;
- the front window is the topmost ordinary window of an app that isn't Wednesday itself (or the terminal
  Wednesday was started from), because Wednesday's own window is in front while the user types a request.
"""

from __future__ import annotations

from dataclasses import dataclass


class DesktopError(Exception):
    """An action couldn't be done (permission missing, app not found...). The message is for a person."""


@dataclass(frozen=True)
class Window:
    app: str
    pid: int
    title: str
    x: float
    y: float
    width: float
    height: float

    def same_as(self, other: "Window | None", tolerance: float = 4.0) -> bool:
        """The same window, still where it was: same app and title, frame within a few points."""
        return (other is not None and other.pid == self.pid and other.title == self.title
                and abs(other.x - self.x) <= tolerance and abs(other.y - self.y) <= tolerance
                and abs(other.width - self.width) <= tolerance and abs(other.height - self.height) <= tolerance)


@dataclass(frozen=True)
class Control:
    """A button, link, tab, field... in the front window. `ref` is the driver's own handle (kept on this
    computer, never sent to a model)."""

    role: str
    name: str
    x: float
    y: float
    width: float
    height: float
    ref: object = None
    pressable: bool = False

    @property
    def center(self) -> tuple[float, float]:
        return self.x + self.width / 2, self.y + self.height / 2

    def same_place(self, other: "Control", tolerance: float = 4.0) -> bool:
        return (self.role == other.role and self.name == other.name
                and abs(self.x - other.x) <= tolerance and abs(self.y - other.y) <= tolerance)


class Driver:
    """The interface. Coordinates are global screen points, origin top-left (what macOS Accessibility and
    Quartz events both use)."""

    platform = "unknown"

    def problem(self) -> str | None:
        """Why desktop control can't run here right now (a missing permission...), or None."""
        raise NotImplementedError

    def permissions(self) -> dict[str, bool]:
        return {}

    def request_permission(self, which: str) -> None:
        """Ask the system for a permission and open its settings page."""

    def front_window(self) -> Window | None:
        raise NotImplementedError

    def activate(self, window: Window) -> None:
        """Bring the window's app to the front (after the user clicked Allow in Wednesday's window)."""
        raise NotImplementedError

    def controls(self, window: Window) -> list[Control]:
        raise NotImplementedError

    def press(self, control: Control) -> bool:
        """Press a control through accessibility (no pointer movement). False when it can't."""
        return False

    def pointer(self) -> tuple[float, float]:
        raise NotImplementedError

    def move(self, x: float, y: float) -> None:
        raise NotImplementedError

    def click(self, x: float, y: float) -> None:
        raise NotImplementedError

    def scroll(self, dx: int, dy: int) -> None:
        raise NotImplementedError

    def type_text(self, text: str) -> None:
        raise NotImplementedError

    def keys(self, combo: list[str]) -> None:
        raise NotImplementedError

    def user_typing(self) -> bool:
        """A real key was pressed just now (the user is taking over)."""
        return False

    def capture(self, region: tuple[float, float, float, float] | None = None) -> bytes:
        """A PNG of the region (x, y, w, h), or the main display."""
        raise NotImplementedError

    def open_app(self, name: str) -> None:
        raise NotImplementedError

    def open_location(self, target: str) -> None:
        """A folder or an http(s) address, in its default app."""
        raise NotImplementedError
