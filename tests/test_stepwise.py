"""stepwise.py: reading an approved plan's steps and grouping the independent ones."""

from localforge import stepwise

PLAN = """## Proposed plan
**Goal:** x
**Steps:**
1. Create app.py with the server
2. Write README.md [independent]
3. Write docs/usage.md [independent]
4. Write CHANGELOG.md [independent]
5. Add tests in test_app.py
**Checks:** pytest"""


def test_steps_are_read_with_their_markers_and_files():
    steps = stepwise.parse(PLAN)
    assert [s.title for s in steps] == ["Create app.py with the server", "Write README.md", "Write docs/usage.md",
                                        "Write CHANGELOG.md", "Add tests in test_app.py"]
    assert [s.independent for s in steps] == [False, True, True, True, False]
    assert steps[0].files == {"app.py"}


def test_independent_steps_go_together_up_to_the_limit_and_others_alone():
    groups = stepwise.batches(stepwise.parse(PLAN), max_parallel=2)
    assert [[s.number for s in g] for g in groups] == [[1], [2, 3], [4], [5]]


def test_independent_steps_on_the_same_file_are_not_run_together():
    plan = "**Steps:**\n1. Write README.md intro [independent]\n2. Add usage to README.md [independent]"
    assert [[s.number for s in g] for g in stepwise.batches(stepwise.parse(plan))] == [[1], [2]]


def test_each_step_sees_the_plan_what_is_done_and_only_its_own_step():
    steps = stepwise.parse(PLAN)
    done = [stepwise.StepResult(steps[0], True, "Created app.py")]
    text = stepwise.step_task(PLAN, steps[1], done, 5)
    assert "Do step 2 of 5 now, and only this step: Write README.md" in text
    assert "Step 1 (Create app.py with the server): Created app.py" in text


def test_a_failed_step_is_retried_once_with_its_error_then_stops_the_build():
    calls = []

    def run_step(step, text, parallel):
        calls.append((step.number, "first attempt at this step failed" in text))
        if step.number == 2:
            raise RuntimeError("the writer crashed")
        return type("R", (), {"answer": "ok", "stats": None})()

    results, left = stepwise.run_plan(PLAN, run_step)
    assert calls[:3] == [(1, False), (2, False), (2, True)] or (2, True) in calls
    failed = next(r for r in results if not r.ok)
    assert failed.step.number == 2 and "crashed" in failed.error
    assert [s.number for s in left] == [4, 5]


def _result(answer="ok", commands=True):
    from localforge import task_summary
    from localforge.orchestrator import RunStats

    stats = RunStats()
    if commands:
        stats.log.record("run_command", "git status", "ok", "exit code 0\nclean")
    return type("R", (), {"answer": answer, "stats": stats})()


def test_a_step_that_keeps_failing_gets_diagnosed_and_retried_another_way_then_the_plan_goes_on():
    plan = "**Steps:**\n1. Push the branch with `git push origin work`\n2. Summarize the result"
    seen = []

    def run_step(step, text, parallel):
        seen.append((step.number, "recovery round" in text))
        if step.number == 1 and "recovery round 1" not in text:
            raise RuntimeError("fatal: could not read Username")
        return _result("Pushed another way: used the connector's token") if step.number == 1 else _result("wrote notes.md", commands=False)

    results, left = stepwise.run_plan(plan, run_step)
    assert [r.ok for r in results] == [True, True] and not left  # the plan carried on after the recovery
    assert results[0].attempts == 3 and len(results[0].tried) == 2
    assert (1, True) in seen


def test_the_recovery_task_names_everything_already_tried_and_forbids_repeating_it():
    steps = stepwise.parse("**Steps:**\n1. Push with `git push`")
    text = stepwise.recovery_task("plan", steps[0], [], 1, ["could not read Username", "terminal prompts disabled"], 1)
    assert "1. could not read Username" in text and "2. terminal prompts disabled" in text
    assert "Do not repeat anything above" in text and "git's global settings" in text and stepwise.NEEDS_USER in text


def test_a_step_that_needs_the_user_stops_and_says_what_to_do_instead_of_trying_again():
    calls = []

    def run_step(step, text, parallel):
        calls.append(text)
        if "recovery round" in text:
            return _result(f"{stepwise.NEEDS_USER} reconnect GitHub in Connectors with a new token")
        raise RuntimeError("fatal: Authentication failed")

    results, _ = stepwise.run_plan("**Steps:**\n1. Push with `git push`", run_step)
    assert not results[0].ok and results[0].needs_user == "reconnect GitHub in Connectors with a new token"
    assert len(calls) == 3  # two ordinary tries and one diagnosis; it did not spend the second recovery round


def test_a_command_step_that_ran_nothing_is_not_done_even_if_it_says_so():
    steps = stepwise.parse("**Steps:**\n1. Run `git status` to see the branch")
    said_done = _result("Step 1 was already completed earlier in this session.", commands=False)
    assert "never ran anything" in stepwise.check(steps[0], said_done)
    assert stepwise.check(steps[0], _result("clean tree")) is None


def test_an_empty_tool_calls_reply_is_not_an_answer():
    steps = stepwise.parse("**Steps:**\n1. Check things")
    assert "empty reply" in stepwise.check(steps[0], _result('{"tool_calls": []}', commands=False))
    assert "empty reply" in stepwise.check(steps[0], _result("", commands=False))


def test_a_step_whose_file_already_exists_is_done_without_rewriting_it(tmp_path):
    """Reported with a screenshot: "Step 1 of 5: Created src/market_data.py..." shown again and again. The plan
    named files that already existed; the step found nothing to change, and the check sent it back four times."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "market_data.py").write_text("x = 1\n")
    plan = "**Steps:**\n1. Created src/market_data.py with the data fetchers\n2. Write src/new.py"
    statuses = []

    def run_step(step, text, parallel):
        return _result("market_data.py already has everything this step needs", commands=False)

    results, left = stepwise.run_plan(plan, run_step, lambda s, state, t: statuses.append((s.number, state, t)), root=tmp_path)
    assert results[0].ok and results[0].attempts == 1
    assert not results[1].ok  # src/new.py doesn't exist and wasn't written: still not done
    retries = [t for n, state, t in statuses if n == 2 and state == "in_progress" and t]
    assert retries and "last time: it finished without writing new.py" in retries[0]  # each retry says why
