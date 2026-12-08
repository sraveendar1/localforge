"""No paid vendor is assumed: with nothing chosen, nothing is picked for the user."""
from typer.testing import CliRunner

from localforge import config, serve


def _clear(monkeypatch):
    for name in (config.FRONTIER_MODEL_ENV_VAR, config.AUTH_METHOD_ENV_VAR, config.FRONTIER_PROVIDER_ENV_VAR,
                 "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(name, raising=False)


def test_nothing_chosen_means_no_model(monkeypatch):
    _clear(monkeypatch)
    assert config.default_frontier_model() == ""


def test_the_saved_choice_wins(monkeypatch):
    _clear(monkeypatch)
    monkeypatch.setenv(config.FRONTIER_MODEL_ENV_VAR, "gpt-5")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x" * 30)
    assert config.default_frontier_model() == "gpt-5"


def test_a_key_or_sign_in_picks_that_providers_model(monkeypatch):
    _clear(monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", "x" * 30)
    assert config.default_frontier_model() == config.FRONTIER_DEFAULT_MODELS["gemini"]
    _clear(monkeypatch)
    monkeypatch.setenv(config.AUTH_METHOD_ENV_VAR, config.AUTH_CLI_LOGIN)
    monkeypatch.setenv(config.FRONTIER_PROVIDER_ENV_VAR, "openai")
    assert config.default_frontier_model() == config.FRONTIER_DEFAULT_MODELS["openai"]


def test_run_with_nothing_chosen_says_so(monkeypatch):
    import localforge.cli as cli_module
    _clear(monkeypatch)
    result = CliRunner().invoke(cli_module.app, ["run", "a task"])
    assert result.exit_code == 1
    text = " ".join(result.output.split())
    assert "No paid model is chosen" in text and "claude" not in text.lower()


def test_the_app_needs_setup_with_nothing_chosen(monkeypatch):
    ready, why = serve._orchestrator_readiness("", None)
    assert not ready and "no planning model" in why
