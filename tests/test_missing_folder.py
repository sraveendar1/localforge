"""A trusted project folder that was deleted is handled quietly: it leaves the trusted list."""
from pathlib import Path

from localforge import trust


def test_deleted_trusted_folders_are_forgotten(tmp_path):
    keep, gone = tmp_path / "keep", tmp_path / "gone"
    keep.mkdir()
    gone.mkdir()
    trust.trust(keep)
    trust.trust(gone)
    gone.rmdir()
    removed = trust.forget_missing()
    assert removed == [str(gone.resolve())]
    assert str(keep.resolve()) in trust.trusted_folders() and str(gone.resolve()) not in trust.trusted_folders()


def test_nothing_to_forget_changes_nothing(tmp_path):
    trust.trust(tmp_path)
    assert trust.forget_missing() == [] and str(Path(tmp_path).resolve()) in trust.trusted_folders()
