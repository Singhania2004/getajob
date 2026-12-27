import pytest

from getajob.config import CONFIG_ENV, DATA_DIR_ENV, load_settings


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch, tmp_path):
    """Keep tests away from the user's real config and data."""
    monkeypatch.delenv(CONFIG_ENV, raising=False)
    monkeypatch.delenv(DATA_DIR_ENV, raising=False)
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def settings(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text('[general]\ndata_dir = "mydata"\n', encoding="utf-8")
    return load_settings(cfg)
