"""A scripted desktop for tests (and for trying the flow on a machine without a supported driver).
Nothing here touches the real screen, pointer or keyboard."""

from __future__ import annotations

from wednesday.computer.base import Control, DesktopError, Driver, Window


class FakeDriver(Driver):
    platform = "fake"

    def __init__(self, window: Window | None = None, controls: list[Control] | None = None, apps=("Safari", "Notes")):
        self.window = window or Window("Safari", 42, "Shop", 0, 0, 1200, 800)
        self._controls = list(controls if controls is not None else [
            Control("button", "Back", 10, 10, 30, 20, ref="back", pressable=True),
            Control("textfield", "Search", 100, 10, 300, 24, ref="search"),
            Control("button", "Add to cart", 500, 400, 120, 32, ref="cart", pressable=True),
            Control("link", "Reviews", 500, 450, 80, 20, ref="reviews"),
        ])
        self.apps = set(apps)
        self.log: list[tuple] = []
        self._pointer = (600.0, 600.0)
        self.typing = False
        self.missing = None  # set to a string to simulate a missing permission
        self.screen = b"frame-0"  # what capture() returns; change it to make an action "visible"
        self.effect = True  # whether an input changes the screen
        self.activated: list[Window] = []

    # what the tests can change between calls, as a user would
    def user_moves_pointer(self, x: float, y: float) -> None:
        self._pointer = (x, y)

    def set_controls(self, controls: list[Control]) -> None:
        self._controls = list(controls)

    def problem(self):
        return self.missing

    def permissions(self):
        return {"accessibility": self.missing is None, "screen_recording": self.missing is None}

    def front_window(self):
        return self.window

    def activate(self, window):
        self.activated.append(window)

    def controls(self, window):
        return list(self._controls)

    def press(self, control):
        if not control.pressable:
            return False
        self.log.append(("press", control.name))
        self._changed()
        return True

    def pointer(self):
        return self._pointer

    def move(self, x, y):
        self._pointer = (x, y)
        self.log.append(("move", round(x), round(y)))

    def click(self, x, y):
        self._pointer = (x, y)
        self.log.append(("click", round(x), round(y)))
        self._changed()

    def scroll(self, dx, dy):
        self.log.append(("scroll", dx, dy))

    def type_text(self, text):
        self.log.append(("type", text))
        self._changed()

    def keys(self, combo):
        self.log.append(("keys", "+".join(combo)))
        self._changed()

    def user_typing(self):
        return self.typing

    def capture(self, region=None):
        return self.screen

    def open_app(self, name):
        if name not in self.apps:
            raise DesktopError(f"There's no app called “{name}” on this computer.")
        self.log.append(("open_app", name))

    def open_location(self, target):
        self.log.append(("open", target))

    def _changed(self):
        if self.effect:
            n = int(self.screen.split(b"-")[1]) + 1
            self.screen = b"frame-%d" % n
