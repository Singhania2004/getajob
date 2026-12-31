"""Configuration loading.

Resolution order for the config file:
1. ``GETAJOB_CONFIG`` environment variable (absolute path recommended; used by Claude Desktop).
2. ``./config.toml`` in the current working directory.
3. No file: built-in defaults.

Relative paths inside the config file are resolved against the config file's directory,
so the agent behaves the same no matter which directory it is launched from.
``GETAJOB_DATA_DIR`` overrides ``data_dir``.
"""

from __future__ import annotations

import os
import tomllib
from functools import lru_cache
from pathlib import Path
from typing import Literal

import tomlkit
from pydantic import BaseModel, ConfigDict, Field

CONFIG_ENV = "GETAJOB_CONFIG"
DATA_DIR_ENV = "GETAJOB_DATA_DIR"


class ConfigError(Exception):
    """Raised when the config file is missing (when explicitly requested) or invalid."""


class Discovery(BaseModel):
    """Limits that keep requests polite. Unfinished queries continue in the next run."""

    model_config = ConfigDict(extra="forbid")

    hours_old: int = Field(default=168, ge=1)
    # Longer for employers' own pages: a job still listed there is usually still open.
    company_days_old: int = Field(default=15, ge=1)
    results_per_query: int = Field(default=20, ge=1, le=100)
    max_queries_per_source: int = Field(default=6, ge=1)
    delay_seconds: float = Field(default=2.0, ge=0)
    # LinkedIn allows about one search a minute. Its job pages (":pages") are counted separately.
    source_delays: dict[str, float] = {
        "linkedin": 60.0,
        "linkedin:pages": 15.0,
        "eightfold": 10.0,
        "greenhouse": 0.5,
        "lever": 0.5,
        "ashby": 0.5,
        "smartrecruiters": 1.0,
    }
    max_seconds: int = Field(default=90, ge=5)
    max_details: int = Field(default=15, ge=0)
    companies_file: Path = Path("companies.toml")


BoardName = Literal[
    "linkedin", "indeed", "glassdoor", "naukri", "zip_recruiter", "seek", "hellowork", "bayt"
]


class JobSpy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Boards that do not cover a search's country are skipped automatically.
    sites: list[BoardName] = [
        "linkedin", "indeed", "glassdoor", "naukri", "zip_recruiter", "seek", "hellowork"
    ]  # fmt: skip
    # One extra request per job. LinkedIn blocks that quickly, so its descriptions are
    # fetched afterwards for relevant jobs only (discovery.max_details).
    fetch_description: list[BoardName] = ["glassdoor", "naukri"]
    proxies: list[str] = []
    ca_cert: Path | None = None


class Shortlist(BaseModel):
    model_config = ConfigDict(extra="forbid")

    size: int = Field(default=20, ge=1, le=50)
    follow_up_days: int = Field(default=7, ge=1)
    full_reviews: int = Field(default=15, ge=1, le=50)


class AI(BaseModel):
    """Which models the web page uses, by the names Claude Code knows them by."""

    model_config = ConfigDict(extra="forbid")

    quick_model: str = "haiku"
    full_model: str = "sonnet"


class Settings(BaseModel):
    data_dir: Path = Field(default=Path("data"))
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # [profile]
    resume_dir: Path = Field(default=Path("resume"))
    github_username: str | None = None
    portfolio_url: str | None = None
    primary_source: Literal["resume", "portfolio", "github"] = "resume"

    discovery: Discovery = Field(default_factory=Discovery)
    jobspy: JobSpy = Field(default_factory=JobSpy)
    shortlist: Shortlist = Field(default_factory=Shortlist)
    ai: AI = Field(default_factory=AI)

    # Set by the loader, not by users.
    config_path: Path | None = None

    @property
    def db_path(self) -> Path:
        return self.data_dir / "getajob.db"

    @property
    def skill_gaps_path(self) -> Path:
        return self.data_dir / "skill_gaps.yaml"

    @property
    def db_url(self) -> str:
        return f"sqlite:///{self.db_path.as_posix()}"

    @property
    def profile_path(self) -> Path:
        return self.data_dir / "profile.yaml"

    @property
    def searches_path(self) -> Path:
        return self.data_dir / "searches.yaml"

    def delay_for(self, source: str) -> float:
        delays = self.discovery.source_delays
        return delays.get(source, delays.get(source.split(":")[0], self.discovery.delay_seconds))

    @property
    def companies_path(self) -> Path:
        return self.discovery.companies_file

    @property
    def sources_dir(self) -> Path:
        return self.data_dir / "sources"

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"


def load_settings(config_path: Path | str | None = None) -> Settings:
    """Load settings from an explicit path, the env var, ./config.toml, or defaults."""
    explicit = config_path or os.environ.get(CONFIG_ENV)
    path: Path | None
    if explicit:
        path = Path(explicit).expanduser().resolve()
        if not path.is_file():
            raise ConfigError(f"Config file not found: {path}")
    else:
        candidate = Path.cwd() / "config.toml"
        path = candidate.resolve() if candidate.is_file() else None

    raw: dict = {}
    if path is not None:
        try:
            raw = tomllib.loads(path.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"Invalid TOML in {path}: {exc}") from exc

    base_dir = path.parent if path else Path.cwd()
    general = raw.get("general", {})
    if env_data := os.environ.get(DATA_DIR_ENV):
        general["data_dir"] = env_data

    sections = {k: raw[k] for k in ("discovery", "jobspy", "shortlist", "ai") if k in raw}
    try:
        settings = Settings(**general, **raw.get("profile", {}), **sections, config_path=path)
    except ValueError as exc:
        raise ConfigError(f"Invalid settings: {exc}") from exc

    # Joining an absolute path onto base_dir leaves it unchanged.
    settings.data_dir = (base_dir / settings.data_dir).resolve()
    settings.resume_dir = (base_dir / settings.resume_dir).resolve()
    companies = settings.discovery.companies_file
    settings.discovery.companies_file = (base_dir / companies).resolve()
    return settings


def save_links(settings: Settings, github: str | None, portfolio: str | None) -> None:
    """Write the user's links into their config file, leaving the rest of it as it is."""
    path = settings.config_path or Path.cwd() / "config.toml"
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    document = tomlkit.parse(text)
    section = document.setdefault("profile", tomlkit.table())
    for name, value in (("github_username", github), ("portfolio_url", portfolio)):
        if value:
            section[name] = value
        else:
            section.pop(name, None)
        setattr(settings, name, value)
    path.write_text(tomlkit.dumps(document), encoding="utf-8", newline="\n")
    settings.config_path = path


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide settings (cached). Tests should call ``load_settings`` directly."""
    return load_settings()
