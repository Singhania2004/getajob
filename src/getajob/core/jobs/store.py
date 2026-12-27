"""Save postings and merge the ones that advertise the same job."""

from __future__ import annotations

import re
from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from getajob.adapters.base import RawJob
from getajob.core.jobs.models import Job, JobPosting, utcnow

_LEGAL = {
    "ltd", "limited", "inc", "incorporated", "llc", "llp", "plc", "corp", "corporation", "co",
    "company", "pvt", "private", "pty", "gmbh", "ag", "sa", "sas", "srl", "bv", "nv", "ab", "oy",
}  # fmt: skip
_SALARY = ("salary_min", "salary_max", "salary_currency", "salary_period")
_FILL = ("work_mode", "experience", "posted_at", "description")


def tokens(text: str) -> list[str]:
    return re.findall(r"[^\W_]+(?:\+\+|#)?", text.casefold())


def dedupe_key(company: str, title: str) -> str:
    name = tokens(company)
    while len(name) > 1 and name[-1] in _LEGAL:
        name.pop()
    return f"{' '.join(name)}|{' '.join(tokens(title))}"[:400]


def _similar(a: str, b: str) -> bool:
    x, y = set(tokens(a)), set(tokens(b))
    return len(x & y) >= 0.7 * len(x | y)


def _places(locations: Iterable[str]) -> set[str]:
    """Location words without the last part, which is usually the country."""
    return {t for loc in locations for t in tokens(loc.rpartition(",")[0] or loc)}


def _same_job(job: Job, raw: RawJob) -> bool:
    """Company and title already match. When unsure say no: a duplicate beats a hidden job."""
    if job.description and raw.description:
        return _similar(job.description, raw.description)
    return bool(_places(job.locations) & _places(raw.locations))


def _merge(job: Job, raw: RawJob) -> None:
    job.locations = list(dict.fromkeys([*job.locations, *raw.locations]))
    job.employment_types = list(dict.fromkeys([*job.employment_types, *raw.employment_types]))
    for name in _FILL:
        if getattr(job, name) is None:
            setattr(job, name, getattr(raw, name))
    if job.salary_min is None and job.salary_max is None:
        for name in _SALARY:
            setattr(job, name, getattr(raw, name))


def save_jobs(session: Session, raws: Iterable[RawJob]) -> list[Job]:
    """Insert or refresh postings. Returns the jobs not seen before."""
    new: list[Job] = []
    for raw in raws:
        posting = session.scalar(
            select(JobPosting).where(
                JobPosting.source == raw.source, JobPosting.external_id == raw.external_id
            )
        )
        if posting:
            posting.last_seen, posting.closed_at = utcnow(), None
            _merge(posting.job, raw)
            continue
        key = dedupe_key(raw.company, raw.title)
        candidates = session.scalars(select(Job).where(Job.dedupe_key == key))
        job = next((j for j in candidates if _same_job(j, raw)), None)
        if job:
            _merge(job, raw)
        else:
            fields = raw.model_dump(exclude={"source", "external_id", "url", "apply_url"})
            job = Job(dedupe_key=key, **fields)
            session.add(job)
            new.append(job)
        job.postings.append(
            JobPosting(
                source=raw.source,
                external_id=raw.external_id,
                url=raw.url,
                apply_url=raw.apply_url,
                last_seen=utcnow(),
            )
        )
        session.flush()
    return new


def close_missing(session: Session, source: str, board: str, seen: set[str]) -> int:
    """After reading a whole company board, anything no longer on it has closed."""
    postings = session.scalars(
        select(JobPosting).where(
            JobPosting.source == source,
            JobPosting.external_id.startswith(f"{board}:", autoescape=True),
            JobPosting.closed_at.is_(None),
        )
    )
    gone = [p for p in postings if p.external_id not in seen]
    for posting in gone:
        posting.closed_at = utcnow()
    return len(gone)
