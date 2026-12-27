from pathlib import Path

import pytest

from getajob.config import CONFIG_ENV, DATA_DIR_ENV, ConfigError, load_settings


def test_defaults_without_config_file(tmp_path):
    s = load_settings()
    assert s.config_path is None
    assert s.data_dir == (tmp_path / "data").resolve()
    assert s.log_level == "INFO"


def test_relative_data_dir_resolves_against_config_dir(tmp_path, monkeypatch):
    conf_dir = tmp_path / "conf"
    conf_dir.mkdir()
    cfg = conf_dir / "config.toml"
    cfg.write_text('[general]\ndata_dir = "d"\nlog_level = "DEBUG"\n', encoding="utf-8")
    monkeypatch.chdir(Path(tmp_path.anchor))  # launch from elsewhere, like Claude Desktop
    s = load_settings(cfg)
    assert s.data_dir == (conf_dir / "d").resolve()
    assert s.log_level == "DEBUG"


def test_env_var_config_and_data_dir_override(tmp_path, monkeypatch):
    cfg = tmp_path / "c.toml"
    cfg.write_text('[general]\ndata_dir = "ignored"\n', encoding="utf-8")
    monkeypatch.setenv(CONFIG_ENV, str(cfg))
    monkeypatch.setenv(DATA_DIR_ENV, str(tmp_path / "override"))
    s = load_settings()
    assert s.config_path == cfg.resolve()
    assert s.data_dir == (tmp_path / "override").resolve()


def test_missing_explicit_config_raises(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_settings(tmp_path / "nope.toml")


def test_invalid_toml_raises(tmp_path):
    cfg = tmp_path / "bad.toml"
    cfg.write_text("[general\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="Invalid TOML"):
        load_settings(cfg)


def test_invalid_value_raises(tmp_path):
    cfg = tmp_path / "bad.toml"
    cfg.write_text('[general]\nlog_level = "LOUD"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="Invalid"):
        load_settings(cfg)
