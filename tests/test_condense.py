"""Long command output is shortened before the orchestrator reads it (condense.py)."""

from localforge import checks
from localforge.condense import CONDENSE_AT, condense
from localforge.workspace import Workspace


def _pytest_output(failures=3, noise=400):
    lines = ["============ test session starts ============", "platform darwin -- Python 3.12"]
    lines += [f"tests/test_mod{i}.py ........................................ [ {i % 100:2d}%]" for i in range(noise)]
    lines += ["================= FAILURES =================", "____ test_installed ____"]
    for n in range(failures):
        lines += [f"    def test_case_{n}():", f">       assert pick() == 'qwen{n}'", f"E       AssertionError: assert 'gemma' == 'qwen{n}'", f"tests/test_x.py:{10 + n}: AssertionError"]
    lines += ["=========== short test summary info ===========", *[f"FAILED tests/test_x.py::test_case_{n}" for n in range(failures)],
              f"======= {failures} failed, 1350 passed in 95.1s ======="]
    return "\n".join(lines)


def test_short_output_is_left_alone():
    assert condense("exit code 0\nall good") == ("exit code 0\nall good", False)


def test_long_output_keeps_the_failures_and_the_summary_and_drops_the_noise():
    out = _pytest_output()
    short, cut = condense(out)
    assert cut and len(short) < len(out) / 4 and len(short) <= 5000
    for n in range(3):
        assert f"FAILED tests/test_x.py::test_case_{n}" in short
        assert f"AssertionError: assert 'gemma' == 'qwen{n}'" in short
    assert "3 failed, 1350 passed" in short
    assert "test_mod200.py" not in short and "lines ...]" in short


def test_many_failures_still_end_with_the_summary():
    short, _ = condense(_pytest_output(failures=200))
    assert short.rstrip().endswith("200 failed, 1350 passed in 95.1s =======")
    assert len(short) < 6000


def _workspace(tmp_path, scratch=True):
    (tmp_path / "proj").mkdir()
    sp = tmp_path / "scratch"
    sp.mkdir()
    return Workspace(tmp_path / "proj", approver=lambda *a: True, scratch=sp if scratch else None), sp


def test_run_command_shows_the_short_version_and_keeps_the_full_one_in_the_scratchpad(tmp_path):
    ws, sp = _workspace(tmp_path)
    (tmp_path / "proj" / "out.txt").write_text(_pytest_output())
    result = ws.run_command("cat out.txt; exit 1")
    assert result.startswith("exit code 1\n")
    assert "FAILED tests/test_x.py::test_case_2" in result and "scratchpad/command-output/001.txt" in result
    assert len(result) < CONDENSE_AT + 1000
    full = ws.read_file("scratchpad/command-output/001.txt")
    assert "test_mod200.py" in full
    assert checks.failure_kind(result) == "failed"


def test_a_missing_test_runner_is_still_recognised_after_condensing(tmp_path):
    ws, _ = _workspace(tmp_path)
    (tmp_path / "proj" / "out.txt").write_text("x\n" * 3000 + "/usr/bin/python3: No module named pytest\n")
    result = ws.run_command("cat out.txt; exit 1")
    assert "No module named pytest" in result and checks.failure_kind(result) == "cant_run"


def test_without_a_scratchpad_nothing_is_hidden_beyond_the_old_cap(tmp_path):
    ws, _ = _workspace(tmp_path, scratch=False)
    (tmp_path / "proj" / "out.txt").write_text(_pytest_output())
    result = ws.run_command("cat out.txt")
    assert "command-output" not in result and "test_mod399.py" in result
