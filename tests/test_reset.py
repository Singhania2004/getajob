from pathlib import Path

import pytest

from getajob.core import reset
from getajob.core.db import migrate


def fill(settings):
    migrate(settings)
    settings.profile_path.write_text("mine", encoding="utf-8")
    (settings.data_dir / "applications" / "1-x").mkdir(parents=True)
    (settings.data_dir / "models").mkdir()


def test_starting_over_moves_everything_and_erases_nothing(settings):
    fill(settings)
    folder = reset.start_over(settings)
    assert (folder / "profile.yaml").read_text(encoding="utf-8") == "mine"
    assert (folder / "getajob.db").is_file() and (folder / "applications" / "1-x").is_dir()
    assert not settings.profile_path.exists() and settings.db_path.is_file()
    assert (settings.data_dir / "models").is_dir()


def test_a_file_in_use_leaves_everything_as_it_was(settings, monkeypatch):
    fill(settings)
    move = Path.rename

    def rename(self, target):
        if self == settings.profile_path:
            raise PermissionError("in use")
        return move(self, target)

    monkeypatch.setattr(Path, "rename", rename)
    with pytest.raises(reset.ResetError, match="nothing was changed"):
        reset.start_over(settings)
    assert settings.db_path.is_file() and settings.profile_path.is_file()
    assert list((settings.data_dir / "backups").iterdir()) == []


def test_nothing_to_move(settings):
    assert reset.start_over(settings) is None
