"""Run job sources within limits. One failing source never affects the others."""

from __future__ import annotations

import logging
import queue
import random
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from getajob.adapters.base import Adapter, FetchResult, RawJob, Task
from getajob.adapters.career_sites import CareerSiteAdapter
from getajob.adapters.company_boards import CompanyBoardAdapter
from getajob.adapters.details import Detail, fetch_detail, naukri_detail
from getajob.adapters.jobspy_boards import JobSpyAdapter
from getajob.config import Settings
from getajob.core.db import make_engine, make_session_factory
from getajob.core.jobs.models import Job, JobPosting, SourceRun, utcnow
from getajob.core.jobs.store import close_missing, save_jobs, tokens
from getajob.core.match.fit import evaluate, plausible
from getajob.core.search.schema import JobSearch

log = logging.getLogger("getajob.discovery")

COOLDOWN = timedelta(seconds=60)  # doubles with every consecutive block
MAX_COOLDOWN = timedelta(hours=24)
RETRY_DETAILS = timedelta(days=1)
RECHECK_AFTER = timedelta(hours=20)
SAME_SEARCH = timedelta(minutes=30)  # requests closer together than this are one search
_COMPANY_SOURCES = {"greenhouse", "lever", "ashby", "smartrecruiters"}
_MAX_AT_ONCE = 24  # sources; each still gets one request at a time


def cooldown_until(session: Session, source: str) -> datetime | None:
    """When a blocked source may be tried again, or None if it can run now."""
    recent = list(
        session.scalars(
            select(SourceRun)
            .where(SourceRun.source == source)
            .order_by(SourceRun.id.desc())
            .limit(12)
        )
    )
    blocks = 0
    while blocks < len(recent) and recent[blocks].status == "blocked":
        blocks += 1
    if not blocks:
        return None
    wait = min(COOLDOWN * 2 ** (blocks - 1), MAX_COOLDOWN)
    until = recent[0].finished_at.replace(tzinfo=UTC) + wait
    return until if until > utcnow() else None


def _pages(source: str) -> str:
    """Job pages are limited separately from searches, so they get their own cooldown."""
    return f"{source}:pages"


def last_search_start(session: Session) -> datetime | None:
    """When the latest search began, or None if there was none before it to compare with."""
    times = session.scalars(
        select(SourceRun.finished_at)
        .where(SourceRun.status == "ok", ~SourceRun.source.endswith(_pages("")))
        .order_by(SourceRun.finished_at.desc())
    )
    start = None
    for time_ in times:
        if start and start - time_ > SAME_SEARCH:
            return (start - timedelta(minutes=1)).replace(tzinfo=UTC)
        start = time_
    return None


def _read(posting: JobPosting, proxy: str) -> Detail:
    if posting.source == "naukri":
        return naukri_detail(posting.external_id, proxy)
    return fetch_detail(posting.url, proxy)


def _least_recent_first(session: Session, tasks: list[Task]) -> list[Task]:
    """With more queries than one run allows, successive runs work through all of them.

    Internships and other jobs take turns, so a long list of one never crowds out the other.
    """
    last = dict(
        session.execute(
            select(SourceRun.task_key, func.max(SourceRun.id))
            .where(SourceRun.task_key.in_([t.key for t in tasks]))
            .group_by(SourceRun.task_key)
        ).all()
    )
    ordered = sorted(tasks, key=lambda t: last.get(t.key, 0))
    turns: dict[bool, int] = defaultdict(int)
    turn: dict[str, int] = {}
    for task in ordered:
        kind = bool(task.params.get("internship"))
        turn[task.key] = turns[kind]
        turns[kind] += 1
    return sorted(ordered, key=lambda t: turn[t.key])


def _work(
    adapter: Adapter, tasks: list[Task], delay: float, deadline: float, results: queue.Queue
) -> None:
    for i, task in enumerate(tasks):
        if i and delay:
            time.sleep(delay * random.uniform(1, 1.5))
        if time.monotonic() > deadline:
            return
        try:
            result = adapter.fetch(task)
        except Exception as exc:
            log.exception("%s failed", task.key)
            result = FetchResult(error=f"{type(exc).__name__}: {exc}"[:500])
        results.put((task, result))
        if result.blocked:
            return


def _record(session: Session, source: str, key: str, result: Any, found: int, new: int) -> None:
    status = "blocked" if result.blocked else "error" if result.error else "ok"
    session.add(
        SourceRun(
            source=source, task_key=key, status=status, found=found, new=new, error=result.error
        )
    )


def _fetch_details(
    session: Session, settings: Settings, searches: list[JobSearch], deadline: float
) -> dict[str, int]:
    """Get descriptions the boards left out, for the jobs most likely to matter.

    Looks at every stored job, so those missed because of a block are picked up next time.
    """

    def relevance(job: Job) -> tuple[int, float]:
        """The places the user wants most come first. A job already ruled out is not opened."""
        fits = [evaluate(job, s, []) for s in searches]
        return max(((-f.location.rank, f.score) for f in fits if f.eligible), default=(0, 0.0))

    now = utcnow()
    missing = session.scalars(
        select(Job).where(
            Job.description.is_(None),
            Job.first_seen >= now - timedelta(days=30),
            or_(Job.details_tried_at.is_(None), Job.details_tried_at < now - RETRY_DETAILS),
            Job.postings.any(JobPosting.closed_at.is_(None)),
        )
    )
    ranked = sorted(((relevance(j), j) for j in missing), key=lambda x: x[0], reverse=True)
    wanted = [job for (_, score), job in ranked if score > 0]
    stats: dict[str, int] = defaultdict(int)
    blocked: set[str] = set()
    proxies = settings.jobspy.proxies or ["localhost"]
    tried = 0
    for job in wanted:
        if tried >= settings.discovery.max_details:
            break
        # A blocked source must not use up the attempts of the others.
        usable = (
            p
            for p in job.postings
            if not p.closed_at
            and p.source not in blocked
            and not cooldown_until(session, _pages(p.source))
        )
        posting = next(usable, None)
        if posting is None:
            continue
        pages = _pages(posting.source)
        # Pause before each request, the first included: a search may have just finished.
        pause = settings.delay_for(pages)
        if time.monotonic() + pause > deadline:
            break
        time.sleep(pause)
        detail = _read(posting, proxies[tried % len(proxies)])
        tried += 1
        if not detail.blocked:
            job.details_tried_at = utcnow()
        if detail.description:
            job.description = detail.description
            stats["fetched"] += 1
        else:
            stats["failed"] += 1
        if detail.closed:
            posting.closed_at = utcnow()
        if detail.blocked:
            blocked.add(posting.source)
            _record(session, pages, pages, detail, 0, 0)
        session.commit()
    return dict(stats)


def discover(
    settings: Settings,
    searches: list[JobSearch],
    sources: list[str] | None = None,
    adapters: list[Adapter] | None = None,
) -> dict[str, Any]:
    limits = settings.discovery
    if adapters is None:
        adapters = [
            JobSpyAdapter(settings), CompanyBoardAdapter(settings), CareerSiteAdapter(settings)
        ]  # fmt: skip
    engine = make_engine(settings)
    report: dict[str, dict[str, Any]] = {}
    try:
        with make_session_factory(engine)() as session:
            plan: dict[str, tuple[Adapter, list[Task]]] = {}
            notes: list[str] = []
            for adapter in adapters:
                if isinstance(adapter, CareerSiteAdapter):
                    adapter.known = _described(session)
                tasks, skipped = adapter.tasks(searches)
                notes += skipped
                by_source: dict[str, list[Task]] = defaultdict(list)
                for task in tasks:
                    if not sources or task.source in sources:
                        by_source[task.source].append(task)
                for source, items in by_source.items():
                    plan[source] = (adapter, items)

            queues: list[tuple[Adapter, list[Task]]] = []
            for source, (adapter, tasks) in plan.items():
                report[source] = {"queries": 0, "found": 0, "new": 0}
                if until := cooldown_until(session, source):
                    report[source]["cooling_down_until"] = until.isoformat(timespec="seconds")
                    continue
                cap = len(tasks) if source in _COMPANY_SOURCES else limits.max_queries_per_source
                chosen = _least_recent_first(session, tasks)[:cap]
                if waiting := len(tasks) - len(chosen):
                    report[source]["queries_left_for_next_run"] = waiting
                queues.append((adapter, chosen))

            session.commit()  # release the read before the network work starts
            new = _run(session, settings, searches, queues, report)
            deadline = time.monotonic() + limits.max_seconds * 2 / 3
            details = _fetch_details(session, settings, searches, deadline)
            return {
                "new_jobs": len(new),
                "sources": report,
                "descriptions": details,
                "notes": notes,
            }
    finally:
        engine.dispose()


def fetch_descriptions(settings: Settings, searches: list[JobSearch]) -> dict[str, int]:
    """Only the missing descriptions, under the same limits and pauses as a full run."""
    engine = make_engine(settings)
    try:
        with make_session_factory(engine)() as session:
            deadline = time.monotonic() + settings.discovery.max_seconds
            return _fetch_details(session, settings, searches, deadline)
    finally:
        engine.dispose()


def _worth_storing(
    session: Session, result: FetchResult, source: str, searches: list[JobSearch], since: date
) -> list[RawJob]:
    """Company boards list every job they have: keep the recent ones that could suit a search."""
    if not result.complete_board:
        return result.jobs
    stored = set(session.scalars(select(JobPosting.external_id).where(JobPosting.source == source)))
    return [
        j
        for j in result.jobs
        if j.external_id in stored
        or (
            (j.posted_at is None or j.posted_at >= since)
            and plausible(j.title, j.locations, j.work_mode, searches, j.employment_types)
        )
    ]


def _described(session: Session) -> set[str]:
    """Adverts already read, so their pages are not opened again."""
    query = select(JobPosting.external_id).join(Job).where(Job.description.is_not(None))
    return set(session.scalars(query))


def _run(
    session: Session,
    settings: Settings,
    searches: list[JobSearch],
    queues: list,
    report: dict[str, Any],
) -> list[Job]:
    """Sources run side by side, each one sequentially; only this thread touches the DB."""
    if not queues:
        return []
    results: queue.Queue = queue.Queue()
    deadline = time.monotonic() + settings.discovery.max_seconds
    since = date.today() - timedelta(days=settings.discovery.company_days_old)
    new: list[Job] = []
    with ThreadPoolExecutor(max_workers=min(len(queues), _MAX_AT_ONCE)) as pool:
        futures = [
            pool.submit(
                _work, adapter, tasks, settings.delay_for(tasks[0].source), deadline, results
            )
            for adapter, tasks in queues
        ]
        while not (all(f.done() for f in futures) and results.empty()):
            try:
                task, result = results.get(timeout=0.2)
            except queue.Empty:
                continue
            wanted = _worth_storing(session, result, task.source, searches, since)
            added = save_jobs(session, wanted)
            if result.complete_board:
                seen = {j.external_id for j in result.jobs}
                close_missing(session, task.source, result.complete_board, seen)
            _record(session, task.source, task.key, result, len(result.jobs), len(added))
            session.commit()
            new += added
            row = report[task.source]
            row["queries"] += 1
            row["found"] += len(result.jobs)
            row["new"] += len(added)
            if result.blocked:
                row["blocked"] = True
            if result.error:
                row.setdefault("errors", []).append(result.error)
                log.warning("%s: %s", task.key, result.error)
    return new


def _visit(session: Session, settings: Settings, job: Job, pause: bool = False) -> str:
    """Look for proof that a job is open or closed. Returns open, closed or unknown.

    The employer's own page decides, so it is asked first; then each place that advertises it.
    """
    outcome = "unknown"
    proxies = settings.jobspy.proxies or ["localhost"]
    live = [p for p in job.postings if p.closed_at is None]
    employer = dict.fromkeys(
        p.apply_url for p in live if (p.apply_url or "").startswith(("http://", "https://"))
    )
    for i, url in enumerate(employer):
        if pause:
            time.sleep(1)
        detail = fetch_detail(url, proxies[i % len(proxies)], public_only=True)
        if detail.closed:
            for posting in live:
                posting.closed_at = utcnow()
            outcome = "closed"
            break
        named = set(tokens(job.title))
        if detail.description or (named and named <= set(tokens(detail.page_title))):
            job.description = job.description or detail.description
            outcome = "open"
            break
    for i, posting in enumerate(live if outcome == "unknown" else []):
        pages = _pages(posting.source)
        if cooldown_until(session, pages):
            continue
        if pause:
            time.sleep(settings.delay_for(pages))
        detail = _read(posting, proxies[i % len(proxies)])
        if detail.blocked:
            _record(session, pages, pages, detail, 0, 0)
        if detail.closed:
            posting.closed_at = utcnow()
        elif detail.description:
            job.description = job.description or detail.description
            posting.last_seen = utcnow()
            outcome = "open"
            break
    if live and all(p.closed_at for p in live):
        outcome = "closed"
    job.checked_at, job.check_result = utcnow(), outcome
    session.commit()
    return outcome


def recheck(settings: Settings, job_ids: list[int]) -> dict[str, int]:
    """Check whether these jobs are still open, those checked longest ago first."""
    counts = {"open": 0, "closed": 0, "unknown": 0}
    engine = make_engine(settings)
    deadline = time.monotonic() + settings.discovery.max_seconds * 2 / 3
    try:
        with make_session_factory(engine)() as session:
            found = {j.id: j for j in session.scalars(select(Job).where(Job.id.in_(job_ids)))}
            jobs = [found[i] for i in job_ids if i in found]
            old = utcnow() - RECHECK_AFTER

            def known(job: Job) -> bool:
                """Checked lately, or just seen in a search. A closed job seen again is not."""
                times = [job.checked_at, *(p.last_seen for p in job.postings if not p.closed_at)]
                recent = any(t and t.replace(tzinfo=UTC) >= old for t in times)
                return recent and job.check_result != "closed"

            due = [j for j in jobs if not known(j)]
            due.sort(key=lambda j: j.checked_at.timestamp() if j.checked_at else 0)
            for job in due:
                if time.monotonic() > deadline:
                    break
                counts[_visit(session, settings, job, pause=True)] += 1
    finally:
        engine.dispose()
    return counts


def get_job(settings: Settings, job_id: int) -> tuple[Job, list[JobPosting]] | None:
    """A job with its description, fetching it now if it is still missing."""
    engine = make_engine(settings)
    try:
        with make_session_factory(engine)() as session:
            job = session.get(Job, job_id)
            if job is None:
                return None
            if not job.description:
                _visit(session, settings, job)
            return job, list(job.postings)
    finally:
        engine.dispose()


def check_open(settings: Settings, job_id: int) -> str:
    """Look at the advert now: open, closed, or unknown when the site gives no clear answer."""
    engine = make_engine(settings)
    try:
        with make_session_factory(engine)() as session:
            job = session.get(Job, job_id)
            if job is None:
                return "unknown"
            return _visit(session, settings, job)
    finally:
        engine.dispose()
