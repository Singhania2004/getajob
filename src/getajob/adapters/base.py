"""The contract every job source implements."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from getajob.core.search.schema import EmploymentType, JobSearch, WorkMode


class RawJob(BaseModel):
    """One posting, normalized. None means the source did not say; never guess."""

    model_config = ConfigDict(str_strip_whitespace=True)

    source: str
    external_id: str
    url: str
    apply_url: str | None = None
    title: str = Field(min_length=1)
    company: str = Field(min_length=1)
    locations: list[str] = Field(default_factory=list)
    work_mode: WorkMode | None = None
    employment_types: list[EmploymentType] = Field(default_factory=list)
    experience: str | None = None
    posted_at: date | None = None
    description: str | None = None
    salary_min: float | None = None
    salary_max: float | None = None
    salary_currency: str | None = None
    salary_period: Literal["hour", "day", "week", "month", "year"] | None = None


@dataclass(frozen=True)
class Task:
    """One request to a source. ``key`` identifies it across runs, for fair rotation."""

    source: str
    key: str
    params: dict[str, Any] = field(compare=False, hash=False)
    search_id: str | None = None


@dataclass
class FetchResult:
    jobs: list[RawJob] = field(default_factory=list)
    error: str | None = None
    blocked: bool = False  # rate limited or refused: the source goes into a cooldown
    complete_board: str | None = None  # set when ``jobs`` is everything open on that board


class Adapter(Protocol):
    def tasks(self, searches: list[JobSearch]) -> tuple[list[Task], list[str]]:
        """Requests to make for these searches, and notes about anything skipped."""
        ...

    def fetch(self, task: Task) -> FetchResult:
        """Never raises: problems are reported in the result."""
        ...


_EMPLOYMENT: list[tuple[str, EmploymentType]] = [
    (r"intern(ship)?|trainee", "internship"),
    (r"full.?time|permanent|regular", "full_time"),
    (r"part.?time", "part_time"),
    (r"contract(or)?|fixed.?term", "contract"),
    (r"freelance", "freelance"),
    (r"temp(orary)?|seasonal", "temporary"),
    (r"apprentice(ship)?", "apprenticeship"),
]


def employment_types(text: str | None) -> list[EmploymentType]:
    cleaned = (text or "").replace("_", " ")
    return [v for p, v in _EMPLOYMENT if re.search(rf"\b(?:{p})\b", cleaned, re.I)]


def html_to_text(markup: str) -> str:
    text = re.sub(r"<(script|style)\b.*?</\1>", "", markup, flags=re.S | re.I)
    text = re.sub(r"<li\b[^>]*>", "\n- ", text, flags=re.I)
    text = re.sub(r"<br\s*/?>|</(p|div|ul|ol|h[1-6]|tr)>", "\n", text, flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    lines = [re.sub(r"[ \t\xa0]+", " ", line).strip() for line in text.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
