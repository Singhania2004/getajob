"""Job boards through JobSpy: LinkedIn, Indeed, Naukri, Glassdoor and others."""

from __future__ import annotations

import logging
import math
from typing import Any

from getajob.adapters.base import FetchResult, RawJob, Task, employment_types
from getajob.config import Settings
from getajob.core.match.fit import LEVEL_WORDS, is_internship
from getajob.core.match.level import title_level
from getajob.core.match.places import neighbour
from getajob.core.search.schema import JobSearch

log = logging.getLogger("getajob.adapters.jobspy")

# Boards that only list jobs in certain countries (JobSpy's names for them).
_COVERAGE = {
    "naukri": {"india"},
    "zip_recruiter": {"usa", "canada"},
    "hellowork": {"france"},
    "seek": {
        "australia", "hong kong", "indonesia", "malaysia",
        "new zealand", "philippines", "singapore", "thailand",
    },
}  # fmt: skip
_NEEDS_COUNTRY = {"indeed", "glassdoor", *_COVERAGE}
_IGNORES_REMOTE = {"linkedin", "naukri"}
# Boards that understand OR: one request can ask for every role instead of one each.
_COMBINES = {"linkedin", "indeed"}
_LINKEDIN_PAGE = 10  # without a proxy it soon refuses a second page
_JUNIOR = ["intern", "internship", "trainee", "junior", "graduate", "fresher"]
_PERIODS = {
    "hourly": "hour", "daily": "day", "weekly": "week", "monthly": "month", "yearly": "year",
}  # fmt: skip
_WORK_MODES = {"hybrid": "hybrid", "work from office": "onsite", "remote": "remote"}


def country_of(location: str | None) -> str | None:
    """'Lyon, France' -> 'france'. None if no known country is named."""
    from jobspy.model import Country

    for part in reversed((location or "").split(",")):
        try:
            return Country(part).value
        except ValueError:
            continue
    return None


def _without_level(role: str) -> str:
    return " ".join(w for w in role.split() if w.casefold() not in LEVEL_WORDS)


def combined_terms(site: str, search: JobSearch) -> list[str]:
    """All roles in one query; first only junior jobs, if that is the level wanted."""

    def any_of(names: list[str]) -> str:
        unique = {n.casefold(): n.replace('"', "") for n in names if n}
        return (" OR " if site == "linkedin" else " or ").join(f'"{n}"' for n in unique.values())

    def titled(names: list[str]) -> str:
        return f"({any_of(names)})" if site == "linkedin" else f"title:({any_of(names)})"

    plain = [r for r in search.roles if _without_level(r) == r]
    subjects = []
    for role in search.roles:
        subject = _without_level(role)
        # "AI" alone, from "AI Intern", would match far too much.
        subjects.append(subject if " " in subject or role in plain else role)
    terms = []
    if {"student", "entry"} & set(search.seniority.values if search.seniority else []):
        if site == "linkedin":
            terms.append(f"{titled(subjects)} AND ({' OR '.join(_JUNIOR)})")
        else:
            terms.append(f"{titled(subjects)} ({' or '.join(_JUNIOR)})")
    return [*terms, titled(plain or search.roles)]


def _present(value: Any) -> Any:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    return value if str(value).strip() not in ("", "None", "nan", "NaT") else None


class JobSpyAdapter:
    def __init__(self, settings: Settings) -> None:
        self.limits = settings.discovery
        self.config = settings.jobspy
        self._calls = 0

    def tasks(self, searches: list[JobSearch]) -> tuple[list[Task], list[str]]:
        tasks: dict[str, Task] = {}
        notes: dict[str, None] = {}
        for search in searches:
            for site in self.config.sites:
                if site in _COMBINES:
                    # Few enough to pair every query with every place, the junior ones first.
                    terms = combined_terms(site, search)
                    covered = self._covered(site, search.everywhere(), notes)
                    pairs = [(term, place) for term in terms for place in covered]
                else:
                    pairs = []
                    interns = [r for r in search.roles if is_internship(r)]
                    others = [r for r in search.roles if r not in interns]
                    elsewhere = search.for_types(["internship"])
                    groups = [(search, search.roles)]
                    if elsewhere is not search:
                        groups = [(search, others), (elsewhere, interns)]
                    for wish, terms in groups:
                        covered = self._covered(site, wish, notes)
                        # One run makes only a few of these queries: alternate between places.
                        pairs += [
                            (term, covered[(n + shift) % len(covered)])
                            for shift in range(len(covered))
                            for n, term in enumerate(terms)
                        ]
                for term, (location, flag, country) in pairs:
                    # A combined query is long, so its key names it: which one, of which search.
                    label = f"{search.id}:{terms.index(term)}" if site in _COMBINES else term
                    parts = (site, label, location or "", "remote" if flag else "")
                    key = "|".join(parts).casefold()
                    params = {"term": term, "location": location, "country": country}
                    params["remote"] = flag
                    if site not in _COMBINES:
                        params["internship"] = title_level(term, []) == "student"
                    tasks.setdefault(key, Task(site, key, params, search.id))
        return list(tasks.values()), list(notes)

    def _covered(
        self, site: str, search: JobSearch, notes: dict[str, None]
    ) -> list[tuple[str | None, bool, str | None]]:
        """The search's places this board lists jobs in, as (location, remote, country)."""
        covered = []
        for location, remote in self._places(search):
            country = country_of(location)
            if site in _NEEDS_COUNTRY and country is None:
                where = f"{location!r} names no known country" if location else "no location"
                notes[f"{site} skipped for {search.id!r}: {where}."] = None
            elif country in _COVERAGE.get(site, {country}):
                covered.append((location, remote and site not in _IGNORES_REMOTE, country))
        if site == "indeed":
            covered += [
                (town, False, country)
                for location, remote, country in covered
                if location and not remote and (town := neighbour(location))
            ]
        return covered

    @staticmethod
    def _places(search: JobSearch) -> list[tuple[str | None, bool]]:
        locations = (search.locations.values if search.locations else []) or [None]
        modes = search.work_modes.values if search.work_modes else []
        places: list[tuple[str | None, bool]] = []
        if modes != ["remote"]:
            places += [(x, False) for x in locations]
        elif search.work_modes.strength != "must":
            # "Leeds or remote": the city counts too. A whole country adds nothing to remote.
            places += [(x, False) for x in locations if x and ("," in x or not country_of(x))]
        if "remote" in modes:
            # A remote job is rarely listed under the user's own city: search the whole country.
            countries = [x.split(",")[-1].strip() if country_of(x) else x for x in locations if x]
            places += [(x, True) for x in dict.fromkeys(countries or [None])]
        return places

    def _proxies(self) -> list[str] | None:
        """JobSpy restarts its round-robin on every call, so advance the starting point here."""
        proxies = self.config.proxies
        if not proxies:
            return None
        start = self._calls % len(proxies)
        return [*proxies[start:], *proxies[:start]]

    def fetch(self, task: Task) -> FetchResult:
        result = self._fetch_once(task)
        if result.blocked and len(self.config.proxies) > 1:
            result = self._fetch_once(task)  # one retry, through the next proxy
        return result

    def _fetch_once(self, task: Task) -> FetchResult:
        from jobspy import scrape_jobs

        params, site = task.params, task.source
        location = params["location"]
        if site == "naukri" and location:  # searches by city; the country is implied
            city = location.split(",")[0].strip()
            location = None if country_of(city) else city
        proxies = self._proxies()
        self._calls += 1
        try:
            frame = scrape_jobs(
                site_name=[site],
                search_term=params["term"],
                location=location,
                is_remote=params["remote"],
                country_indeed=params["country"],
                results_wanted=self._wanted(site),
                hours_old=self.limits.hours_old,
                fetch_description=site in self.config.fetch_description,
                proxies=proxies,
                ca_cert=self.config.ca_cert,
                verbose=0,
            )
        except Exception as exc:  # a broken board must not end the run
            return self._failed(f"{type(exc).__name__}: {exc}")
        jobs = [job for row in frame.to_dict("records") if (job := self._job(site, row))]
        if error := frame.attrs.get("errors", {}).get(site):
            failed = self._failed(error)
            failed.jobs = jobs
            return failed
        return FetchResult(jobs)

    def _wanted(self, site: str) -> int:
        if site == "linkedin" and not self.config.proxies:
            return min(_LINKEDIN_PAGE, self.limits.results_per_query)
        # One combined query replaces many, so it may return more.
        return self.limits.results_per_query * (2 if site in _COMBINES else 1)

    def _failed(self, message: str) -> FetchResult:
        for proxy in self.config.proxies:
            if proxy != "localhost":  # proxy URLs hold credentials
                message = message.replace(proxy, "[proxy]")
        blocked = any(sign in message for sign in ("429", "403", "blocked"))
        return FetchResult(error=message[:500], blocked=blocked)

    @staticmethod
    def _job(site: str, row: dict[str, Any]) -> RawJob | None:
        row = {k: _present(v) for k, v in row.items()}
        if not (row["id"] and row["title"] and row["company"] and row["job_url"]):
            return None
        mode = _WORK_MODES.get(str(row["work_from_home_type"] or "").casefold())
        salary = {}
        # An estimate by the board is not what the employer offers, so it is not kept.
        if row["salary_source"] != "estimated" and (row["min_amount"] or row["max_amount"]):
            salary = {
                "salary_min": row["min_amount"],
                "salary_max": row["max_amount"],
                "salary_currency": row["currency"],
                "salary_period": _PERIODS.get(str(row["interval"])),
            }
        return RawJob(
            source=site,
            external_id=row["id"],
            url=row["job_url"],
            apply_url=row["job_url_direct"],
            title=row["title"],
            company=row["company"],
            locations=[row["location"]] if row["location"] else [],
            # is_remote=False only means "not flagged", so it is not recorded as on-site.
            work_mode="remote" if row["is_remote"] else mode,
            employment_types=employment_types(row["job_type"]),
            experience=row["experience_range"] or row["job_level"],
            posted_at=row["date_posted"],
            description=row["description"],
            **salary,
        )
