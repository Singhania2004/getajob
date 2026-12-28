"""Job boards through JobSpy: LinkedIn, Indeed, Naukri, Glassdoor and others."""

from __future__ import annotations

import logging
import math
from typing import Any

from getajob.adapters.base import FetchResult, RawJob, Task, employment_types
from getajob.config import Settings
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
            places = [(x, remote, country_of(x)) for x, remote in self._places(search)]
            for site in self.config.sites:
                covered = []
                for location, remote, country in places:
                    if site in _NEEDS_COUNTRY and country is None:
                        where = (
                            f"{location!r} names no known country" if location else "no location"
                        )
                        notes[f"{site} skipped for {search.id!r}: {where}."] = None
                    elif country in _COVERAGE.get(site, {country}):
                        covered.append((location, remote and site not in _IGNORES_REMOTE, country))
                # One run makes only a few of these queries, so alternate between the places.
                for shift in range(len(covered)):
                    for n, role in enumerate(search.roles):
                        location, flag, country = covered[(n + shift) % len(covered)]
                        parts = (site, role, location or "", "remote" if flag else "")
                        key = "|".join(parts).casefold()
                        params = {"term": role, "location": location, "country": country}
                        params["remote"] = flag
                        tasks.setdefault(key, Task(site, key, params, search.id))
        return list(tasks.values()), list(notes)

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
                results_wanted=self.limits.results_per_query,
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
