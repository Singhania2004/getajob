"""Large employers' own career sites, searched the way their public page searches.

These sites list thousands of jobs, so each is asked a few short questions, limited to the user's
country. Only jobs whose title and place could suit are kept, and only those are opened.
"""

from __future__ import annotations

import html
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx
import pycountry

from getajob.adapters.base import FetchResult, RawJob, Task, employment_types, html_to_text
from getajob.adapters.company_boards import Company, load_companies
from getajob.config import Settings
from getajob.core.jobs.store import tokens
from getajob.core.match.fit import LEVEL_WORDS, plausible
from getajob.core.match.level import level_fit
from getajob.core.match.places import city_name, parse_place
from getajob.core.search.schema import JobSearch

MAX_TERMS = 3  # questions per search and employer
DETAILS_PER_TASK = 6
_MODES = {"remote": "remote", "hybrid": "hybrid", "onsite": "onsite", "on-site": "onsite"}


def search_terms(roles: list[str], limit: int = MAX_TERMS) -> list[str]:
    """The few roles that between them name the most different work."""
    plain = [" ".join(w for w in r.split() if w.casefold() not in LEVEL_WORDS) for r in roles]
    left, chosen, covered = [r for r in dict.fromkeys(plain) if r], [], set()
    # "AI" left over from "AI Intern" is too vague if a fuller name has it too.
    whole = [r for r in left if " " in r or r in roles]
    left = whole or left
    # "Associate Data Scientist" adds nothing to "Data Scientist".
    left = [r for r in left if not any(set(tokens(o)) < set(tokens(r)) for o in left)]
    while left and len(chosen) < limit:
        best = max(left, key=lambda r: len(set(tokens(r)) - covered) / len(tokens(r)))
        if chosen and not set(tokens(best)) - covered:
            break
        chosen.append(best)
        covered |= set(tokens(best))
        left.remove(best)
    return chosen


def _town(search: JobSearch, country: str | None) -> str | None:
    """The first city the user named there, for sites that return few jobs at a time."""
    for place in search.locations.values if search.locations else []:
        found = parse_place(place)
        if found.cities and country in found.countries:
            return f"{city_name(place)}, {_name(country)}"
    return None


def _countries(search: JobSearch) -> list[str | None]:
    places = search.locations.values if search.locations else []
    codes = sorted({c for p in places for c in parse_place(p).countries})
    return codes or [None]


def _name(code: str) -> str:
    return pycountry.countries.get(alpha_2=code).name


def _day(value: Any) -> date | None:
    """Epoch seconds, an ISO date or 'December 29, 2026'."""
    try:
        if isinstance(value, int | float):
            return datetime.fromtimestamp(value, UTC).date()
        if re.match(r"\d{4}-\d\d-\d\d", value or ""):
            return date.fromisoformat(value[:10])
        return datetime.strptime(value, "%B %d, %Y").date() if value else None
    except (ValueError, OSError, OverflowError):
        return None


@dataclass
class _Ask:
    """One question to one site."""

    client: httpx.Client
    company: Company
    term: str
    country: str | None
    entry: bool  # the user wants a first job or internship
    town: str | None = None
    roles: list[str] = field(default_factory=list)

    @property
    def base(self) -> str:
        return f"https://{self.company.board}"

    def job(self, source_id: Any, **fields: Any) -> RawJob:
        return RawJob(
            source=self.company.ats,
            external_id=f"{self.company.board}:{source_id}",
            company=self.company.name,
            **fields,
        )

    def get(self, url: str, **params: Any) -> httpx.Response:
        return self.client.get(url, params=params or None).raise_for_status()


def _eightfold(ask: _Ask) -> list[RawJob]:
    params = {"domain": ask.company.site, "query": ask.term, "start": 0, "sort_by": "timestamp"}
    if ask.country:
        params["location"] = ask.town or _name(ask.country)
    data = ask.get(f"{ask.base}/api/pcsx/search", **params).json()["data"]
    return [
        ask.job(
            job["id"],
            url=f"{ask.base}{job['positionUrl']}",
            title=job["name"],
            locations=job.get("locations") or [],
            work_mode=_MODES.get((job.get("workLocationOption") or "").casefold()),
            posted_at=_day(job.get("postedTs")),
        )
        for job in data["positions"]
    ]


def _eightfold_text(ask: _Ask, job_id: str) -> str:
    url = f"{ask.base}/api/pcsx/position_details"
    data = ask.get(url, position_id=job_id, domain=ask.company.site, hl="en").json()["data"]
    return data.get("jobDescription") or ""


_PHENOM = {"lang": "en_global", "deviceType": "desktop", "country": "global"}


def _phenom(ask: _Ask) -> list[RawJob]:
    body = _PHENOM | {
        "pageName": "search-results", "ddoKey": "refineSearch", "from": 0, "size": 100,
        "jobs": True, "counts": True, "all_fields": ["country"], "siteType": "external",
        "keywords": ask.term, "global": True,
        "selected_fields": {"country": [_name(ask.country)]} if ask.country else {},
    }  # fmt: skip
    reply = ask.client.post(f"{ask.base}/widgets", json=body).raise_for_status().json()
    jobs = []
    for job in reply["refineSearch"]["data"]["jobs"]:
        places = job.get("multi_location") or [job.get("cityStateCountry") or job.get("location")]
        jobs.append(
            ask.job(
                job["jobSeqNo"],
                url=f"{ask.base}/global/en/job/{quote(job['jobSeqNo'])}",
                apply_url=job.get("applyUrl"),
                title=job["title"],
                locations=[p for p in places if isinstance(p, str) and p],
                work_mode=_MODES.get((job.get("RemoteType") or "").casefold()),
                employment_types=employment_types(job.get("type")),
                posted_at=_day(job.get("postedDate")),
            )
        )
    return jobs


def _phenom_text(ask: _Ask, job_id: str) -> str:
    body = _PHENOM | {
        "pageName": "job-details", "ddoKey": "jobDetail", "jobSeqNo": job_id,
        "siteType": "external",
    }  # fmt: skip
    reply = ask.client.post(f"{ask.base}/widgets", json=body).raise_for_status().json()
    return reply["jobDetail"]["data"]["job"].get("description") or ""


def _oracle_find(ask: _Ask, **options: Any) -> dict[str, Any]:
    finder = {"siteNumber": ask.company.site, "facetsList": "LOCATIONS", **options}
    text = ",".join(f"{k}={v}" for k, v in finder.items())
    url = f"{ask.base}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
    reply = ask.get(
        url,
        onlyData="true",
        expand="requisitionList.secondaryLocations",
        finder=f"findReqs;{text}",
    )
    return reply.json()["items"][0]


def _oracle(ask: _Ask) -> list[RawJob]:
    where = {}
    keyword = re.sub(r"[,;=\"]", " ", ask.term)
    if ask.country:
        # Every employer numbers its places differently.
        facets = _oracle_find(ask, limit=1, keyword=keyword).get("locationsFacet") or []
        name = _name(ask.country)
        place = next((f["Id"] for f in facets if f["Name"] == name), None)
        if place is None:
            return []
        where = {"selectedLocationsFacet": place}
        time.sleep(1)
    where["sortBy"] = "POSTING_DATES_DESC"
    found = _oracle_find(ask, limit=50, keyword=keyword, **where)
    site = ask.company.site_path or ask.company.site
    jobs = []
    for job in found.get("requisitionList") or []:
        others = [x.get("Name") for x in job.get("secondaryLocations") or []]
        jobs.append(
            ask.job(
                job["Id"],
                url=f"{ask.base}/hcmUI/CandidateExperience/en/sites/{site}/job/{job['Id']}",
                title=job["Title"],
                locations=[x for x in [job.get("PrimaryLocation"), *others] if x],
                work_mode=_MODES.get((job.get("WorkplaceType") or "").casefold()),
                posted_at=_day(job.get("PostedDate")),
            )
        )
    return jobs


def _oracle_text(ask: _Ask, job_id: str) -> str:
    url = f"{ask.base}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
    finder = f'ById;Id="{job_id}",siteNumber={ask.company.site}'
    job = ask.get(url, expand="all", onlyData="true", finder=finder).json()["items"][0]
    names = ("ExternalDescriptionStr", "ExternalResponsibilitiesStr", "ExternalQualificationsStr")
    return "<br>".join(job.get(n) or "" for n in names)


def _amazon(ask: _Ask) -> list[RawJob]:
    params: dict[str, Any] = {"base_query": ask.term, "result_limit": 100, "sort": "recent"}
    if ask.country:
        params["normalized_country_code[]"] = pycountry.countries.get(alpha_2=ask.country).alpha_3
    if ask.entry:
        params["industry_experience[]"] = "less_than_1_year"
    jobs = []
    for job in ask.get(f"{ask.base}/en/search.json", **params).json()["jobs"]:
        parts = [("", "description"), ("Basic qualifications", "basic_qualifications"),
                 ("Preferred qualifications", "preferred_qualifications")]  # fmt: skip
        text = "<br><br>".join(f"{title}<br>{job[k]}" for title, k in parts if job.get(k))
        jobs.append(
            ask.job(
                job["id_icims"],
                url=f"{ask.base}{job['job_path']}",
                title=job["title"],
                locations=[job.get("normalized_location") or job["location"]],
                employment_types=employment_types(job.get("job_schedule_type")),
                posted_at=_day(job.get("posted_date")),
                description=html_to_text(text) or None,
            )
        )
    return jobs


def _google(ask: _Ask) -> list[RawJob]:
    """Only the first page of results: Google's robots.txt closes the others."""
    params = {"q": ask.term, "sort_by": "date"}
    if ask.country:
        params["location"] = _name(ask.country)
    if ask.entry:
        params["target_level"] = "EARLY"
    url = f"{ask.base}/about/careers/applications/jobs/results/"
    page = ask.get(url, **params).text
    found = re.search(r"key: 'ds:1'.*?data:(\[.*?\]), sideChannel", page, re.S)
    if not found:
        raise ValueError("the results page has changed")
    jobs = []
    for job in json.loads(found[1])[0] or []:
        text = "<br>".join(x[1] for x in (job[10], job[3], job[4]) if x and x[1])
        jobs.append(
            ask.job(
                job[0],
                url=f"{url}{job[0]}",
                title=job[1],
                locations=[x[0] for x in job[9] or []],
                posted_at=_day(job[12][0]) if job[12] else None,
                description=html_to_text(text) or None,
            )
        )
    return jobs


def _smartrecruiters(ask: _Ask) -> list[RawJob]:
    url = f"https://api.smartrecruiters.com/v1/companies/{ask.company.board}/postings"
    where = {"country": ask.country.lower()} if ask.country else {}
    reply = ask.get(url, limit=100, **where).json()
    found = reply["content"]
    if reply["totalFound"] > 100:  # too many to list, so ask for the user's kind of work
        for term in search_terms(ask.roles):
            time.sleep(1)
            found += ask.get(url, limit=100, q=term, **where).json()["content"]
    jobs = []
    for job in {j["id"]: j for j in found}.values():
        place = job.get("location") or {}
        remote, hybrid = place.get("remote"), place.get("hybrid")
        jobs.append(
            ask.job(
                job["id"],
                url=f"https://jobs.smartrecruiters.com/{ask.company.board}/{job['id']}",
                title=job["name"],
                locations=[x] if (x := place.get("fullLocation")) else [],
                work_mode="remote" if remote else "hybrid" if hybrid else None,
                employment_types=employment_types((job.get("typeOfEmployment") or {}).get("label")),
                posted_at=_day(job.get("releasedDate")),
            )
        )
    return jobs


def _smartrecruiters_text(ask: _Ask, job_id: str) -> str:
    url = f"https://api.smartrecruiters.com/v1/companies/{ask.company.board}/postings/{job_id}"
    sections = ask.get(url).json()["jobAd"]["sections"]
    names = ("jobDescription", "qualifications", "additionalInformation")
    return "<br>".join((sections.get(n) or {}).get("text") or "" for n in names)


_SITES: dict[str, tuple[Callable, Callable | None]] = {
    "eightfold": (_eightfold, _eightfold_text),
    "phenom": (_phenom, _phenom_text),
    "oracle": (_oracle, _oracle_text),
    "amazon": (_amazon, None),
    "google": (_google, None),
    "smartrecruiters": (_smartrecruiters, _smartrecruiters_text),
}


class CareerSiteAdapter:
    def __init__(self, settings: Settings) -> None:
        self.companies = [c for c in load_companies(settings.companies_path) if c.ats in _SITES]
        self.pause = 1.0
        self.oldest = timedelta(days=settings.discovery.company_days_old)
        self.known: set[str] = set()  # external ids already stored with their description

    def tasks(self, searches: list[JobSearch]) -> tuple[list[Task], list[str]]:
        tasks: dict[str, Task] = {}
        for search in searches:
            for company in self.companies:
                # A source of its own, so one employer's refusal does not stop the others.
                source = f"{company.ats}:{company.board}"[:32]
                shared = company.ats == "smartrecruiters"  # one host serves them all
                if shared:
                    source = company.ats
                for country in _countries(search.everywhere()):
                    levels = search.seniority.values if search.seniority else []
                    terms = search_terms(search.roles) + ["intern"] * ("student" in levels)
                    for term in [""] if shared else terms:
                        key = "|".join((company.ats, company.board, term, country or ""))
                        params = {"company": company, "term": term, "country": country}
                        params["search"] = search
                        key = key.casefold()
                        tasks.setdefault(key, Task(source, key, params, search.id))
        return list(tasks.values()), []

    def fetch(self, task: Task) -> FetchResult:
        company, search = task.params["company"], task.params["search"]
        wanted = set(search.seniority.values if search.seniority else [])
        entry = bool(wanted) and wanted <= {"student", "entry"}
        look, read = _SITES[company.ats]
        headers = {"User-Agent": "Mozilla/5.0", "Accept-Language": "en"}
        try:
            with httpx.Client(headers=headers, timeout=20, follow_redirects=True) as client:
                country = task.params["country"]
                town = _town(search, country)
                ask = _Ask(client, company, task.params["term"], country, entry, town, search.roles)
                since = date.today() - self.oldest
                jobs = [
                    j
                    for j in look(ask)
                    if (j.posted_at is None or j.posted_at >= since)
                    and plausible(j.title, j.locations, j.work_mode, [search], j.employment_types)
                ]
                error = self._read_texts(ask, read, jobs, search) if read else None
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            return FetchResult(error=f"{company.name}: HTTP {status}", blocked=status in (403, 429))
        except (
            httpx.HTTPError,
            ValueError,
            KeyError,
            TypeError,
            IndexError,
            AttributeError,
        ) as exc:
            return FetchResult(error=f"{company.name}: {type(exc).__name__}: {exc}"[:500])
        return FetchResult(jobs, error=error, blocked=bool(error))

    def _read_texts(
        self, ask: _Ask, read: Callable, jobs: list[RawJob], search: JobSearch
    ) -> str | None:
        """Open the adverts worth reading. The rest wait for a later search."""
        opened = 0
        for job in jobs:
            if job.external_id in self.known or opened >= DETAILS_PER_TASK:
                continue
            if level_fit(search, job.title, None, None).status in ("too_senior", "too_junior"):
                continue
            time.sleep(self.pause)
            opened += 1
            try:
                text = read(ask, job.external_id.partition(":")[2])
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in (403, 429):
                    return f"{ask.company.name}: HTTP {exc.response.status_code}"
                continue
            except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError):
                continue
            text = html.unescape(text) if "&lt;" in text else text
            job.description = html_to_text(text) or None
            if job.description:
                self.known.add(job.external_id)
        return None
