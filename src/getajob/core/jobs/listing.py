"""Browse stored jobs. Ordering here is a rough title/location match, not a judgement of fit."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from getajob.core.jobs.models import Job, JobPosting, utcnow
from getajob.core.jobs.store import dedupe_key, tokens
from getajob.core.match.fit import for_job, title_match
from getajob.core.match.mode import work_mode
from getajob.core.match.places import display_place, location_fit
from getajob.core.search.schema import JobSearch

_CLOSENESS = {"match": 1.0, "unknown": 0.3, "elsewhere": 0.0}


def _location(job: Job, search: JobSearch) -> float:
    fit = location_fit(
        job.locations, work_mode(job), for_job(search, job.title, job.employment_types)
    )
    return _CLOSENESS[fit.status] / (1 + fit.rank)


def _excluded(job: Job, search: JobSearch) -> bool:
    def company(name: str) -> str:
        return dedupe_key(name, "")

    if company(job.company) in {company(c) for c in search.exclude_companies}:
        return True
    text = " " + " ".join(tokens(f"{job.title} {job.description or ''}")) + " "
    return any(f" {' '.join(tokens(k))} " in text for k in search.exclude_keywords)


def open_urls(job: Job) -> dict[str, str]:
    return {p.source: p.url for p in job.postings if p.closed_at is None}


def summary(job: Job) -> dict[str, Any]:
    salary = None
    if job.salary_min or job.salary_max:
        amounts = [f"{x:,.0f}" for x in (job.salary_min, job.salary_max) if x]
        parts = [job.salary_currency, "-".join(dict.fromkeys(amounts))]
        parts.append(f"per {job.salary_period}" if job.salary_period else None)
        salary = " ".join(p for p in parts if p)
    fields = {
        "id": job.id,
        "title": job.title,
        "company": job.company,
        "locations": [display_place(x) for x in job.locations],
        "work_mode": work_mode(job),
        "employment_types": job.employment_types,
        "experience": job.experience,
        "salary": salary,
        "posted": job.posted_at.isoformat() if job.posted_at else None,
        "urls": open_urls(job),
    }
    return {k: v for k, v in fields.items() if v}


def list_jobs(
    session: Session,
    search: JobSearch | None = None,
    query: str | None = None,
    company: str | None = None,
    seen_within_days: int = 30,
    new_within_hours: int | None = None,
    include_loose: bool = False,
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    statement = select(Job).where(
        Job.postings.any(
            JobPosting.closed_at.is_(None)
            & (JobPosting.last_seen >= utcnow() - timedelta(days=seen_within_days))
        )
    )
    if new_within_hours:
        statement = statement.where(Job.first_seen >= utcnow() - timedelta(hours=new_within_hours))
    jobs = list(session.scalars(statement))
    if company:
        jobs = [j for j in jobs if set(tokens(company)) <= set(tokens(j.company))]
    if search:
        jobs = [j for j in jobs if not _excluded(j, search)]
    roles = [query] if query else search.roles if search else []

    def rank(job: Job) -> tuple:
        here = _location(job, search) if search else 1.0
        return scores[job.id], here, job.posted_at or date.min, job.id

    scores = {j.id: title_match(j.title, roles) if roles else 1.0 for j in jobs}
    # Boards search loosely, so many titles share at most a word like "engineer" with the role.
    close = [j for j in jobs if scores[j.id] > 0.5]
    loose = len(jobs) - len(close)
    jobs = jobs if include_loose else close
    jobs.sort(key=rank, reverse=True)
    result = {"total": len(jobs), "jobs": [summary(j) for j in jobs[offset : offset + limit]]}
    if loose and not include_loose:
        result["loose_title_matches_not_shown"] = loose
    return result
