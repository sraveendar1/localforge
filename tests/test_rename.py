"""LocalForge was renamed Wednesday. Everything an earlier install left behind must keep working:
the settings folder, each project's own folder, and settings still named LOCALFORGE_*."""

from __future__ import annotations

import os
import stat

import pytest

from wednesday import config, memory


@pytest.fixture
def homes(tmp_path, monkeypatch):
    """A fake home with an old ~/.config/localforge, and the default (not overridden) config location."""
    old, new = tmp_path / ".config" / "localforge", tmp_path / ".config" / "wednesday"
    old.mkdir(parents=True)
    monkeypatch.delenv("WEDNESDAY_CONFIG_DIR", raising=False)
    monkeypatch.delenv("LOCALFORGE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(config, "LEGACY_CONFIG_DIR", old)
    monkeypatch.setattr(config, "CONFIG_DIR", new)
    monkeypatch.setattr(config, "CONFIG_FILE", new / "config.env")
    return old, new


def test_the_old_settings_folder_moves_once_with_its_keys_renamed(homes):
    old, new = homes
    (old / "config.env").write_text("ANTHROPIC_API_KEY=sk-test\nLOCALFORGE_THEME=dark\n# a comment\n")
    (old / "trusted_folders.json").write_text('["/tmp/project"]')
    (old / "locks").mkdir()

    moved = config.migrate_config_dir()

    assert set(moved) == {"config.env", "trusted_folders.json"}
    assert (new / "config.env").read_text() == "ANTHROPIC_API_KEY=sk-test\nWEDNESDAY_THEME=dark\n# a comment\n"
    assert stat.S_IMODE((new / "config.env").stat().st_mode) == 0o600  # it holds API keys
    assert (new / "trusted_folders.json").read_text() == '["/tmp/project"]'
    assert not old.exists()  # nothing left but locks, so the old folder is gone
    assert config.migrate_config_dir() == []  # once


def test_settings_already_in_the_new_folder_are_never_overwritten(homes):
    old, new = homes
    new.mkdir(parents=True)
    (new / "config.env").write_text("WEDNESDAY_THEME=light\n")
    (old / "config.env").write_text("LOCALFORGE_THEME=dark\n")
    (old / "history").write_text("old history")

    assert config.migrate_config_dir() == ["history"]
    assert (new / "config.env").read_text() == "WEDNESDAY_THEME=light\n"
    assert (old / "config.env").exists()  # kept where it was, not lost


def test_a_chosen_config_folder_is_left_alone(homes, monkeypatch):
    old, _ = homes
    (old / "config.env").write_text("X=1\n")
    monkeypatch.setenv("WEDNESDAY_CONFIG_DIR", "/somewhere/else")
    assert config.migrate_config_dir() == []
    assert (old / "config.env").exists()


def test_old_setting_names_are_read_as_new_ones(monkeypatch):
    monkeypatch.setenv("LOCALFORGE_KEEP_ALIVE", "10m")
    monkeypatch.delenv("WEDNESDAY_KEEP_ALIVE", raising=False)
    monkeypatch.setenv("LOCALFORGE_JUDGE", "off")
    monkeypatch.setenv("WEDNESDAY_JUDGE", "on")
    config.adopt_env()
    assert os.environ["WEDNESDAY_KEEP_ALIVE"] == "10m"
    assert os.environ["WEDNESDAY_JUDGE"] == "on"  # the new name wins


def test_saving_rewrites_an_old_key_without_beating_the_new_one(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "config.env")
    (tmp_path / "config.env").write_text("WEDNESDAY_THEME=light\nLOCALFORGE_THEME=dark\nLOCALFORGE_JUDGE=off\n")
    config.save({"ANTHROPIC_API_KEY": "sk-x"})
    text = (tmp_path / "config.env").read_text()
    assert "LOCALFORGE_" not in text
    assert "WEDNESDAY_THEME=light" in text and "WEDNESDAY_JUDGE=off" in text and "ANTHROPIC_API_KEY=sk-x" in text


def test_a_projects_old_folder_becomes_dot_wednesday(tmp_path):
    old = tmp_path / ".localforge"
    (old / "memory").mkdir(parents=True)
    (old / "session.md").write_text("where we left off")
    (old / ".gitignore").write_text("*\n")

    folder = memory.project_dir(tmp_path)

    assert folder == (tmp_path / ".wednesday").resolve()
    assert (folder / "session.md").read_text() == "where we left off"
    assert (folder / ".gitignore").exists()
    assert not old.exists()


def test_file_tools_never_touch_either_project_folder(tmp_path):
    from wednesday.workspace import Workspace, WorkspaceError

    ws = Workspace(tmp_path, lambda *a: True)
    for name in (".wednesday/MEMORY.md", ".localforge/MEMORY.md"):
        with pytest.raises(WorkspaceError):
            ws.resolve(name)


def test_both_command_names_run_the_app():
    import tomllib
    from pathlib import Path

    scripts = tomllib.loads((Path(__file__).parent.parent / "pyproject.toml").read_text())["project"]["scripts"]
    assert scripts["wednesday"] == scripts["localforge"] == "wednesday.cli:app"
