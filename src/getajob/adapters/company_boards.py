"""Company career pages with a documented public API that lists every open job."""

from __future__ import annotations

import html
import re
import tomllib
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from getajob.adapters.base import FetchResult, RawJob, Task, employment_types, html_to_text
from getajob.config import ConfigError, Settings
from getajob.core.files import format_errors
from getajob.core.search.schema import JobSearch

_WORK_MODES = {"remote": "remote", "hybrid": "hybrid", "onsite": "onsite", "on-site": "onsite"}


class Company(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1)
    ats: Literal[
        "greenhouse",
        "lever",
        "ashby",
        "eightfold",
        "phenom",
        "oracle",
        "amazon",
        "google",
        "smartrecruiters",
    ]
    # The name in the board's URL or, for the employers' own sites, the site's host name.
    board: str = Field(pattern=r"^[A-Za-z0-9._-]+$")
    region: Literal["us", "eu"] = "us"  # only Lever has a separate EU host
    site: str | None = Field(None, pattern=r"^[A-Za-z0-9._-]+$")  # see companies.example.toml
    site_path: str | None = Field(None, pattern=r"^[A-Za-z0-9._-]+$")

    @model_validator(mode="after")
    def _complete(self) -> Company:
        if self.ats in ("eightfold", "oracle") and not self.site:
            raise ValueError(f"{self.name}: {self.ats} needs `site`")
        return self


def load_companies(path: Path) -> list[Company]:
    if not path.is_file():
        return []
    try:
        entries = tomllib.loads(path.read_text(encoding="utf-8")).get("company", [])
        return [Company.model_validate(entry) for entry in entries]
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid TOML in {path}: {exc}") from exc
    except ValidationError as exc:
        raise ConfigError(f"{path} is invalid: {format_errors(exc)}") from exc


def _greenhouse(company: Company, data: Any) -> list[RawJob]:
    return [
        RawJob(
            source="greenhouse",
            external_id=f"{company.board}:{job['id']}",
            url=job["absolute_url"],
            title=job["title"],
            company=company.name,
            locations=[x] if (x := (job.get("location") or {}).get("name")) else [],
            posted_at=(job.get("first_published") or job.get("updated_at") or "")[:10] or None,
            description=html_to_text(html.unescape(job.get("content") or "")) or None,
        )
        for job in data["jobs"]
    ]


def _lever(company: Company, data: Any) -> list[RawJob]:
    jobs = []
    for job in data:
        categories = job.get("categories") or {}
        sections = [job.get("descriptionPlain") or ""]
        sections += [f"{x['text']}\n{html_to_text(x['content'])}" for x in job.get("lists") or []]
        sections.append(job.get("additionalPlain") or "")
        pay = job.get("salaryRange") or {}
        period = re.search(r"hour|day|week|month|year", pay.get("interval") or "")
        created = job.get("createdAt")
        jobs.append(
            RawJob(
                source="lever",
                external_id=f"{company.board}:{job['id']}",
                url=job["hostedUrl"],
                apply_url=job.get("applyUrl"),
                title=job["text"],
                company=company.name,
                locations=categories.get("allLocations")
                or [x for x in [categories.get("location")] if x],
                work_mode=_WORK_MODES.get(job.get("workplaceType") or ""),
                employment_types=employment_types(categories.get("commitment")),
                posted_at=datetime.fromtimestamp(created / 1000, UTC).date() if created else None,
                description="\n\n".join(s.strip() for s in sections if s.strip()) or None,
                salary_min=pay.get("min"),
                salary_max=pay.get("max"),
                salary_currency=pay.get("currency"),
                salary_period=period.group() if period else None,
            )
        )
    return jobs


def _ashby(company: Company, data: Any) -> list[RawJob]:
    jobs = []
    for job in data["jobs"]:
        if job.get("isListed") is False:
            continue
        others = [x.get("location") for x in job.get("secondaryLocations") or []]
        mode = _WORK_MODES.get((job.get("workplaceType") or "").casefold())
        place = job.get("location")
        country = ((job.get("address") or {}).get("postalAddress") or {}).get("addressCountry")
        if place and country and country.casefold() not in place.casefold():
            place = f"{place}, {country}"
        jobs.append(
            RawJob(
                source="ashby",
                external_id=f"{company.board}:{job['id']}",
                url=job["jobUrl"],
                apply_url=job.get("applyUrl"),
                title=job["title"],
                company=company.name,
                locations=[x for x in [place, *others] if x],
                work_mode="remote" if job.get("isRemote") else mode,
                employment_types=employment_types(
                    re.sub(r"(?<=[a-z])(?=[A-Z])", " ", job.get("employmentType") or "")
                ),
                posted_at=(job.get("publishedAt") or "")[:10] or None,
                description=job.get("descriptionPlain") or None,
            )
        )
    return jobs


def _url(company: Company) -> str:
    if company.ats == "greenhouse":
        return f"https://boards-api.greenhouse.io/v1/boards/{company.board}/jobs?content=true"
    if company.ats == "ashby":
        return f"https://api.ashbyhq.com/posting-api/job-board/{company.board}"
    host = "api.eu.lever.co" if company.region == "eu" else "api.lever.co"
    return f"https://{host}/v0/postings/{company.board}?mode=json"


_PARSERS: dict[str, Callable[[Company, Any], list[RawJob]]] = {
    "greenhouse": _greenhouse,
    "lever": _lever,
    "ashby": _ashby,
}


class CompanyBoardAdapter:
    """Fetches each configured company's whole board, whatever the search."""

    def __init__(self, settings: Settings) -> None:
        self.companies = [c for c in load_companies(settings.companies_path) if c.ats in _PARSERS]

    def tasks(self, searches: list[JobSearch]) -> tuple[list[Task], list[str]]:
        return [
            Task(c.ats, f"{c.ats}|{c.board}".casefold(), {"company": c}) for c in self.companies
        ], []

    def fetch(self, task: Task) -> FetchResult:
        company: Company = task.params["company"]
        try:
            response = httpx.get(_url(company), timeout=30, headers={"User-Agent": "getajob"})
            if response.status_code == 404:
                return FetchResult(
                    error=f"{company.name}: no {company.ats} board {company.board!r}."
                )
            response.raise_for_status()
            jobs = _PARSERS[company.ats](company, response.json())
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            return FetchResult(error=f"{company.name}: HTTP {status}", blocked=status in (403, 429))
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            return FetchResult(error=f"{company.name}: {type(exc).__name__}: {exc}"[:500])
        return FetchResult(jobs, complete_board=company.board)
