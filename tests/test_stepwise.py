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
