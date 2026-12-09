"""The automatic choice recommends a fast planner that fits beside the
writers, and a manual pick that will be slow here, or won't fit in memory with
the other models, gets a plain warning (never a refusal)."""

import pytest

from localforge import config, delegate_target, model_advice
from localforge.hardware import GPU, HardwareProfile, apple_bandwidth


def _mac(ram, chip):
    return HardwareProfile(os="Darwin", arch="arm64", cpu_cores=12, ram_gb=ram, free_disk_gb=500,
                           gpus=[GPU(name=chip, vram_gb=ram * 0.75, backend="metal")],
                           memory_bandwidth_gbps=apple_bandwidth(chip, ram))


M4_16, M4_MAX_64 = _mac(16, "Apple M4"), _mac(64, "Apple M4 Max")


def test_a_big_mac_is_recommended_the_fast_mixture_of_experts_planner():
    assert model_advice.recommended_planner(M4_MAX_64) == "qwen3-coder:30b"
    assert model_advice.recommended_planner(M4_MAX_64, {"gemma3:27b", "qwen3-coder:30b"}) == "qwen3-coder:30b"


def test_a_small_mac_is_recommended_a_planner_that_fits_beside_the_writer():
    assert model_advice.recommended_planner(M4_16) == "qwen2.5-coder:7b"


def test_a_slow_planner_is_warned_about_with_the_faster_choice_named():
    warning = model_advice.planner_warning("gemma3:27b", M4_MAX_64)
    assert warning.startswith("Slower here") and "tokens/s" in warning and "qwen3-coder:30b ~" in warning


def test_the_recommended_planner_gets_no_warning():
    assert model_advice.planner_warning("qwen3-coder:30b", M4_MAX_64) is None
    assert model_advice.planner_warning("qwen2.5-coder:7b", M4_16) is None  # the best this Mac has


def test_a_model_that_cannot_run_here_is_left_to_the_refusal_not_warned():
    assert model_advice.planner_warning("gemma3:27b", M4_16) is None


def test_a_writer_pinned_so_models_cannot_all_stay_loaded_is_warned():
    warning = model_advice.writer_warning("docs", "mistral-small3.2:24b", M4_MAX_64, None, "ollama/gemma3:27b")
    assert warning and "won't stay loaded" in warning.lower() and "GB" in warning
    assert model_advice.writer_warning("docs", "mistral-small3.2:24b", M4_MAX_64, None, "ollama/qwen3-coder:30b") is None


def test_unknown_models_get_no_warning():
    assert model_advice.planner_warning("someone/custom:9b", M4_MAX_64) is None


def test_the_app_marks_the_recommended_planner_and_warns_on_writers(monkeypatch):
    from localforge import serve

    monkeypatch.setattr(serve, "detect_hardware", lambda: M4_MAX_64)
    monkeypatch.setattr(serve, "_installed_model_names", lambda *_: {"gemma3:27b", "qwen3-coder:30b", "mistral-small3.2:24b"})
    monkeypatch.setattr(serve.model_fit, "installed_sizes", lambda: {"gemma3:27b": 17.4, "qwen3-coder:30b": 18.6, "mistral-small3.2:24b": 15.0})
    monkeypatch.setenv(config.FRONTIER_MODEL_ENV_VAR, "ollama/gemma3:27b")
    rows = {r["name"]: r for r in serve._delegate_options("docs")["local"]}
    assert rows["mistral-small3.2:24b"]["warning"] and "stay loaded" in rows["mistral-small3.2:24b"]["warning"]
    assert sum(r["recommended"] for r in rows.values()) <= 1
    suggested = serve._suggested_local_models(M4_MAX_64, {"gemma3:27b": 17.4})
    tagged = [r["name"] for r in suggested if serve.RECOMMENDED_PLANNER in r["roles"]]
    assert tagged == ["qwen3-coder:30b"] and suggested[0]["name"] == "qwen3-coder:30b"


def test_automatic_gives_each_role_its_own_model_and_they_fit_in_memory_together():
    from localforge.catalog import load_catalog, resident_capacity_gb, running_gb

    plan = model_advice.automatic_plan(M4_MAX_64, {"gemma3:27b", "qwen3-coder:30b", "mistral-small3.2:24b"}, "ollama/qwen3-coder:30b")
    names = {r["model"] for r in plan["roles"].values()}
    assert len(names) == 3 and plan["roles"]["coding"]["model"] == "qwen3-coder:30b"
    # the three installed big models (~61 GB) can't all stay loaded; the plan never overfills memory
    sizes = {e.name: running_gb(e) for e in load_catalog() if e.name in names}  # a model listed under two roles counts once
    assert sum(sizes.values()) <= resident_capacity_gb(M4_MAX_64)


def test_automatic_downloads_the_good_model_when_none_is_installed():
    plan = model_advice.automatic_plan(M4_MAX_64, {"qwen2.5-coder:7b"}, "claude-sonnet-5-5")
    assert "qwen3-coder:30b" in plan["downloads"] and plan["download_gb"] > 10


def test_an_installed_model_as_good_as_the_pick_saves_the_download():
    plan = model_advice.automatic_plan(M4_16, {"qwen2.5-coder:7b"}, "")
    assert plan["downloads"] == [] and plan["roles"]["coding"]["installed"]


def test_the_panels_show_what_automatic_really_runs(monkeypatch):
    from localforge import serve

    monkeypatch.setattr(serve, "detect_hardware", lambda: M4_MAX_64)
    monkeypatch.setattr(serve, "_installed_model_names", lambda *_: {"gemma3:27b", "qwen3-coder:30b", "mistral-small3.2:24b"})
    monkeypatch.setenv(config.FRONTIER_MODEL_ENV_VAR, "ollama/qwen3-coder:30b")
    snap = serve._advanced_model_snapshot()
    plan = model_advice.automatic_plan(M4_MAX_64, {"gemma3:27b", "qwen3-coder:30b", "mistral-small3.2:24b"}, "ollama/qwen3-coder:30b")
    assert snap["general"]["auto_model"] == plan["roles"]["general"]["model"]  # the panel says what Automatic runs
    assert plan["roles"]["docs"]["model"] in snap["docs"]["description"]
