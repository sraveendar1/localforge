"""Desktop control (phase 2 of docs/WEDNESDAY_PLAN.md), driven against a fake desktop: every safety rule
ported from Opensky, and how the planner and the app reach it."""

from __future__ import annotations

import io
import json

import pytest

from wednesday import approvals, computer
from wednesday.computer.base import Control, Window
from wednesday.computer.controller import Controller, parse_keys
from wednesday.computer.fake import FakeDriver


class Reviewer:
    """Stands in for the person: answers every review, and records what was asked."""

    def __init__(self, answer=True, during=None):
        self.answer, self.during, self.asked = answer, during, []

    def __call__(self, kind, title, detail):
        self.asked.append((kind, title, detail, approvals.take_preview()))
        if self.during:
            self.during()
        return self.answer


@pytest.fixture(autouse=True)
def _reset():
    computer.STOP.clear()
    approvals.set_god_mode(False)
    yield
    computer.STOP.clear()
    approvals.set_god_mode(False)


def make(answer=True, during=None, **kw):
    driver = FakeDriver(**kw)
    reviewer = Reviewer(answer, during)
    clock = [1000.0]
    c = Controller(driver, reviewer, clock=lambda: clock[0], sleep=lambda s: None)
    return driver, reviewer, c, clock


def inputs(driver):
    return [e for e in driver.log if e[0] in ("press", "click", "type", "keys")]


def test_look_lists_numbered_controls_and_never_field_values():
    driver, _, c, _ = make()
    out = c.look()
    assert "Front window: Safari — “Shop”" in out
    assert "3. button “Add to cart”" in out and "2. textfield “Search”" in out
    assert driver.log == []  # looking touches nothing


def test_every_click_is_reviewed_and_a_decline_does_nothing():
    driver, reviewer, c, _ = make(answer=False)
    c.look()
    out = c.click("3")
    assert reviewer.asked and reviewer.asked[0][0] == "desktop_input"
    assert "Add to cart" in reviewer.asked[0][1] and reviewer.asked[0][3] == b"frame-0"  # with a picture of the area
    assert "declined" in out and inputs(driver) == []


def test_an_allowed_click_presses_the_button_once_after_bringing_its_window_back():
    driver, _, c, _ = make()
    c.look()
    out = c.click("Add to cart")
    assert inputs(driver) == [("press", "Add to cart")]  # through accessibility: the pointer stays put
    assert driver.activated == [driver.window]
    assert "The screen changed" in out


def test_a_control_without_accessibility_press_is_clicked_at_its_centre():
    driver, _, c, _ = make()
    c.look()
    c.click("4")  # the Reviews link isn't pressable in the fake
    assert inputs(driver) == [("click", 540, 460)]


def test_godmode_and_auto_approve_never_skip_desktop_input():
    approvals.set_god_mode(True)
    assert approvals.skips_asking("desktop_input", auto=True, always_allow={"desktop_input"}) is False
    assert approvals.skips_asking("write") is True and approvals.skips_asking("push") is True
    approvals.set_god_mode(False)
    assert approvals.skips_asking("push", auto=True) is False and approvals.skips_asking("write", auto=True) is True
    assert approvals.may_always_allow("desktop_input") is False and approvals.may_always_allow("delete") is False


def test_nothing_is_clicked_if_the_window_changed_during_the_review():
    def user_switches():
        driver.window = Window("Mail", 7, "Inbox", 0, 0, 1000, 700)

    driver, _, c, _ = make(during=lambda: user_switches())
    c.look()
    out = c.click("3")
    assert "isn't in front" in out and inputs(driver) == []


def test_nothing_is_clicked_if_the_button_moved_during_the_review():
    def page_reflows():
        driver.set_controls([Control("button", "Add to cart", 500, 700, 120, 32, ref="cart", pressable=True)])

    driver, _, c, _ = make(during=lambda: page_reflows())
    c.look()
    out = c.click("3")
    assert "moved or disappeared" in out and inputs(driver) == []


def test_moving_the_pointer_takes_over_and_nothing_more_happens():
    driver, _, c, _ = make()
    c.look()
    driver.user_moves_pointer(100, 100)
    out = c.scroll("down")
    assert "You moved the pointer" in out and not [e for e in driver.log if e[0] == "scroll"]


def test_typing_on_the_keyboard_takes_over():
    driver, _, c, _ = make()
    c.look()
    driver.typing = True
    out = c.click("3")
    assert "You're typing" in out and inputs(driver) == []


def test_stop_ends_it_before_the_next_input():
    driver, reviewer, c, _ = make(during=lambda: computer.STOP.set())
    c.look()
    out = c.click("3")
    assert "Stopped" in out and inputs(driver) == []
    assert "Stopped" in c.look()


def test_no_visible_change_is_reported_and_never_retried():
    driver, _, c, _ = make()
    driver.effect = False
    c.look()
    out = c.click("3")
    assert inputs(driver) == [("press", "Add to cart")]  # once
    assert "No visible change" in out and "Don't repeat it" in out


def test_numbers_expire_after_a_change_a_while_or_another_window():
    driver, _, c, clock = make()
    c.look()
    c.click("3")
    assert "no longer apply" in c.click("3")  # the click changed the screen: look again
    c.look()
    clock[0] += 1000
    assert "no longer apply" in c.point("1")
    c.look()
    driver.window = Window("Notes", 9, "Untitled", 0, 0, 800, 600)
    assert "no longer apply" in c.point("1")
    assert "There is no control 9" in (c.look() and c.point("9"))


def test_an_ambiguous_or_unknown_name_is_refused_not_guessed():
    controls = [Control("button", "OK", 0, 0, 10, 10), Control("button", "OK", 50, 0, 10, 10)]
    driver, reviewer, c, _ = make(controls=controls)
    assert "2 controls are named “OK”" in c.click("OK")
    assert "No control named “Cancel”" in c.click("Cancel")
    assert reviewer.asked == [] and inputs(driver) == []


def test_typing_is_reviewed_with_the_text_and_goes_into_the_named_field():
    driver, reviewer, c, _ = make()
    c.look()
    out = c.type_text("pink camera", target="2")
    assert "pink camera" in reviewer.asked[0][2] and "textfield “Search”" in reviewer.asked[0][2]
    assert inputs(driver) == [("click", 250, 22), ("type", "pink camera")]
    assert "Typed 11 characters" in out


def test_navigation_keys_go_ahead_and_other_combinations_are_reviewed():
    driver, reviewer, c, _ = make()
    c.look()
    c.press_keys("down")
    assert reviewer.asked == []
    c.press_keys("cmd+L")
    assert len(reviewer.asked) == 1 and reviewer.asked[0][1].startswith("Press cmd+l")
    assert [e for e in driver.log if e[0] == "keys"] == [("keys", "down"), ("keys", "cmd+l")]
    assert parse_keys("Shift+Cmd+t") == ["shift", "cmd", "t"] and parse_keys("cmd+") == [] and parse_keys("a+b") == []


def test_opening_an_app_a_folder_or_an_address_needs_no_review_but_a_file_does(tmp_path):
    driver, reviewer, c, _ = make()
    assert "Opened Notes" in c.open("Notes")
    assert "There's no app called “Nope”" in c.open("Nope")
    c.open(str(tmp_path))
    c.open("https://example.com")
    assert reviewer.asked == []
    script = tmp_path / "run.command"
    script.write_text("echo hi")
    c.open(str(script))
    assert reviewer.asked and reviewer.asked[0][0] == "desktop_input"
    assert ("open", str(script)) in driver.log  # allowed in this test


def test_a_missing_permission_says_what_to_do_and_does_nothing():
    driver, _, c, _ = make()
    driver.missing = "Wednesday isn't allowed to control this Mac yet. Open System Settings → Accessibility."
    assert "System Settings" in c.look() and driver.log == []


def test_screenshots_go_to_the_scratchpad(tmp_path):
    driver = FakeDriver()
    c = Controller(driver, Reviewer(), scratch=tmp_path, sleep=lambda s: None)
    out = c.look(screenshot=True)
    saved = list((tmp_path / "screenshots").glob("*.png"))
    assert len(saved) == 1 and saved[0].read_bytes() == b"frame-0" and "scratchpad/screenshots/" in out


# --- how the planner and the app reach it ----------------------------------------------------


@pytest.fixture
def fake_desktop(monkeypatch):
    monkeypatch.setenv(computer.DRIVER_ENV, "fake")
    monkeypatch.setattr(computer, "_driver", None)
    return monkeypatch


def test_the_planner_gets_desktop_tools_only_when_switched_on(fake_desktop):
    from wednesday.hardware import HardwareProfile
    from wednesday.tools import build_tool_schemas

    hw = HardwareProfile(os="Darwin", arch="arm64", cpu="Apple M4", cpu_cores=10, ram_gb=16, gpus=[], free_disk_gb=100)
    names = lambda: {s["function"]["name"] for s in build_tool_schemas(hw)}  # noqa: E731
    fake_desktop.setenv(computer.ENABLE_ENV, "off")
    assert not {n for n in names() if n.startswith("desktop_")}
    fake_desktop.setenv(computer.ENABLE_ENV, "on")
    assert set(computer.TOOLS) <= names()
    from wednesday.orchestrator import Conversation

    assert "Working this computer's desktop" in Conversation().system_message()["content"]


def test_the_dispatcher_runs_desktop_tools_through_the_workspace_approver(fake_desktop, tmp_path):
    from wednesday.tools import Dispatcher
    from wednesday.workspace import Workspace

    fake_desktop.setenv(computer.ENABLE_ENV, "on")
    reviewer = Reviewer()
    from wednesday.hardware import HardwareProfile

    hw = HardwareProfile(os="Darwin", arch="arm64", cpu="Apple M4", cpu_cores=10, ram_gb=16, gpus=[], free_disk_gb=100)
    d = Dispatcher(hw, workspace=Workspace(tmp_path, reviewer))
    assert "3. button “Add to cart”" in d.dispatch("desktop_look", {})
    assert "Clicked button “Add to cart”" in d.dispatch("desktop_click", {"target": "3"})
    assert reviewer.asked[0][0] == "desktop_input"
    fake_desktop.setenv(computer.ENABLE_ENV, "off")
    assert "Desktop control is off" in d.dispatch("desktop_look", {})


def _server(tmp_path):
    from wednesday import trust
    from wednesday.orchestrator import Conversation
    from wednesday.serve import StdioServer

    out = io.StringIO()
    (tmp_path / "scratch").mkdir(exist_ok=True)
    trust.trust(tmp_path)
    return StdioServer(tmp_path, "claude-opus-5", None, out=out, run_fn=lambda *a, **k: None,
                       scratch_root=tmp_path / "scratch", conversation=Conversation()), out


def test_the_app_asks_even_in_godmode_and_shows_the_picture(tmp_path):
    import threading

    server, out = _server(tmp_path)
    approvals.set_god_mode(True)
    answer = {}
    def ask():  # the picture travels with the request on the asking thread, as the controller sends it
        approvals.attach_preview(b"\x89PNG-fake")
        answer["ok"] = server.approve("desktop_input", "Click “Buy”", "App: Shop")

    t = threading.Thread(target=ask, daemon=True)
    t.start()
    for _ in range(100):
        events = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        asks = [e for e in events if e["type"] == "approval_request"]
        if asks:
            break
        threading.Event().wait(0.02)
    assert asks and asks[0]["preview"].startswith("data:image/png;base64,") and asks[0]["always_ok"] is False
    server._resolve(asks[0]["id"], "always")
    t.join(2)
    assert answer["ok"] is True and "desktop_input" not in server.always_allow  # "always" never sticks


def test_control_command_switches_it_and_says_how(fake_desktop, tmp_path):
    server, out = _server(tmp_path)
    server.handle({"type": "user_message", "text": "/control on"})
    assert computer.enabled()
    texts = " ".join(e.get("text", "") for e in map(json.loads, out.getvalue().splitlines()) if e["type"] == "system_text")
    assert "Desktop control is on" in texts
    server.handle({"type": "user_message", "text": "/control off"})
    assert not computer.enabled()


# --- end to end: the real app backend and orchestrator loop, a scripted planner, the fake desktop ------


def _reply(tool=None, args=None, text=None, n=[0]):
    from unittest.mock import MagicMock

    n[0] += 1
    if tool:
        call = MagicMock(id=f"call_{n[0]}")
        call.function.name, call.function.arguments = tool, json.dumps(args or {})
        msg = MagicMock(tool_calls=[call], content=None)
        msg.model_dump.return_value = {"role": "assistant", "content": None, "tool_calls": [
            {"id": call.id, "type": "function", "function": {"name": tool, "arguments": call.function.arguments}}]}
    else:
        msg = MagicMock(tool_calls=None, content=text)
        msg.model_dump.return_value = {"role": "assistant", "content": text}
    resp = MagicMock(choices=[MagicMock(message=msg)])
    resp.usage.prompt_tokens = resp.usage.completion_tokens = 1
    return resp


@pytest.mark.parametrize("decision", ["approve", "decline"])
def test_a_desktop_task_end_to_end_waits_for_the_person_even_in_godmode(fake_desktop, tmp_path, decision):
    """“Add the pink camera to the cart”: the planner looks, asks to click; the app shows the review with a
    picture; only the person's answer decides, in GodMode too."""
    import time
    from unittest.mock import patch

    from wednesday import orchestrator as orch
    from wednesday.hardware import HardwareProfile

    fake_desktop.setenv(computer.ENABLE_ENV, "on")
    driver = computer.driver()
    hw = HardwareProfile(os="Darwin", arch="arm64", cpu="Apple M4", cpu_cores=10, ram_gb=16, gpus=[], free_disk_gb=100)
    script = [_reply("desktop_look", {}), _reply("desktop_click", {"target": "3"}), _reply(text="Done: it's in the cart.")]
    sent = []

    def fake_completion(**kw):
        sent.append(kw["messages"])
        return script.pop(0)

    server, out = _server(tmp_path)
    server.run_fn = lambda text, model, **kw: orch.run(text, model, hardware=hw, **kw)
    server.plan_first = False
    approvals.set_god_mode(True)
    events = lambda: [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]  # noqa: E731
    with (patch.object(orch, "completion", side_effect=fake_completion),
          patch.object(orch, "_complete_streaming", side_effect=lambda model, messages, tools, on_text: fake_completion(messages=messages)),
          patch.object(orch, "_installed_models", return_value=set()),
          patch.object(orch.litellm, "completion_cost", return_value=0.0)):
        server.handle({"type": "user_message", "text": "Add the pink camera to the cart"})
        for _ in range(200):
            asks = [e for e in events() if e["type"] == "approval_request"]
            if asks:
                break
            time.sleep(0.02)
        assert asks, [e for e in events() if e["type"] in ("error", "task_summary")][:2]
        assert asks[0]["kind"] == "desktop_input" and asks[0]["preview"].startswith("data:image/png")
        assert inputs(driver) == []  # nothing clicked while the person decides
        server.handle({"type": "approval_response", "id": asks[0]["id"], "decision": decision})
        server._worker.join(10)
    tool_results = [m["content"] for m in sent[-1] if m.get("role") == "tool"]
    if decision == "approve":
        assert inputs(driver) == [("press", "Add to cart")]
        assert any("Clicked button “Add to cart”" in r for r in tool_results)
    else:
        assert inputs(driver) == [] and any("you declined" in r for r in tool_results)
    assert any(e["type"] == "run_finished" for e in events())


def test_listen_command_tells_the_app_to_switch_listen_mode(tmp_path):
    server, out = _server(tmp_path)
    server.handle({"type": "user_message", "text": "/listen on"})
    server.handle({"type": "user_message", "text": "/listen off"})
    events = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
    assert [e["enabled"] for e in events if e["type"] == "listen_mode"] == [True, False]
    assert any("say “Wednesday”" in e.get("text", "") for e in events if e["type"] == "system_text")
