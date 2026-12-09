"""Keys never reach a model or a command it runs (keyguard.py)."""

from localforge import keyguard
from localforge.tools import Dispatcher
from localforge.workspace import Workspace
from localforge.hardware import HardwareProfile

KEY = "sk-ant-api03-" + "A" * 40


def test_commands_a_model_runs_get_no_keys(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    monkeypatch.setenv("LOCALFORGE_GITHUB_TOKEN", "ghp_" + "b" * 36)
    monkeypatch.setenv("MY_SERVICE_PASSWORD", "hunter2hunter2")
    ws = Workspace(tmp_path, approver=lambda *a: True)
    out = ws.run_command("env; echo done")
    assert "ANTHROPIC_API_KEY" not in out and KEY not in out and "ghp_" not in out and "hunter2hunter2" not in out
    assert "PATH=" in out and out.rstrip().endswith("done")


def test_a_key_the_user_chose_to_pass_reaches_the_project_tests_but_is_still_masked(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-" + "c" * 30)
    monkeypatch.setenv(keyguard.PASS_ENV, "OPENAI_API_KEY")
    out = Workspace(tmp_path, approver=lambda *a: True).run_command('test -n "$OPENAI_API_KEY" && echo "$OPENAI_API_KEY"')
    assert "exit code 0" in out and "sk-proj-" not in out and "***" in out


def test_files_and_search_results_are_masked_before_a_model_sees_them(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "AIza" + "d" * 35)
    (tmp_path / ".env").write_text(f"GEMINI_API_KEY=AIza{'d' * 35}\nSTRIPE_SECRET_KEY=whsec_live_abcdef123456\nDEBUG=true\n")
    (tmp_path / "app.py").write_text('client = Client(token="ghp_' + "e" * 36 + '")\n')
    d = Dispatcher(HardwareProfile(os="Linux", arch="x86_64", cpu_cores=4, ram_gb=16, free_disk_gb=50, gpus=[]),
                   workspace=Workspace(tmp_path, approver=lambda *a: True))
    env = d.dispatch("read_file", {"path": ".env"})
    assert "AIza" not in env and "whsec_live" not in env and "DEBUG=true" in env and "STRIPE_SECRET_KEY=***" in env
    found = d.dispatch("search", {"pattern": "token"})
    assert "ghp_" not in found and "***" in found


def test_ordinary_text_is_left_alone():
    text = "def tokenize(s):\n    return s.split()  # the token count\nPASSWORD_MIN_LENGTH = 8"
    assert keyguard.redact(text) == text.replace("PASSWORD_MIN_LENGTH = 8", "PASSWORD_MIN_LENGTH = 8")
    assert not keyguard.is_secret_name("PATH") and keyguard.is_secret_name("OPENAI_API_KEY")
