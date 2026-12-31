"""From everything fetched to the few jobs worth the user's time."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from getajob.config import Settings
from getajob.core import tracker
from getajob.core.db import make_engine, make_session_factory
from getajob.core.filters import JobFilter
from getajob.core.jobs.discovery import last_search_start
from getajob.core.jobs.listing import open_urls, summary
from getajob.core.jobs.models import (
    Application,
    DraftRow,
    Job,
    JobPosting,
    QuickReadRow,
    Review,
    utcnow,
)
from getajob.core.jobs.store import tokens
from getajob.core.match import embeddings
from getajob.core.match.fit import Fit, evaluate, plausible, profile_skills, wishes
from getajob.core.match.quick import QuickRead, candidate_brief, check_quick_read, extract
from getajob.core.match.review import JobReview, check_review, job_facts, verdict
from getajob.core.profile import store as profile_store
from getajob.core.profile.schema import Fact, Profile
from getajob.core.profile.store import dump_profile, load_profile
from getajob.core.search.schema import JobSearch
from getajob.core.search.store import SearchError, dump_search, load_searches, save_search

POSTING_LIMIT = 15_000
SEEN_WITHIN = timedelta(days=30)
_ORDER = {"apply": 0, "maybe": 1}


@dataclass
class Entry:
    job: Job
    fit: Fit
    search: JobSearch
    app: Application | None = None
    read: QuickRead | None = None
    review: JobReview | None = None
    result: dict[str, Any] | None = None  # verdict, score, confidence
    is_new: bool = False  # found by the latest search

    @property
    def verdict(self) -> str | None:
        return self.result["verdict"] if self.result else None

    @property
    def is_open(self) -> bool:
        return any(p.closed_at is None for p in self.job.postings)

    @property
    def in_play(self) -> bool:
        """Open, undecided and not ruled out by a rule."""
        return self.is_open and not self.app and self.fit.eligible

    @property
    def for_today(self) -> bool:
        """Only jobs that have been read in full and found worth considering."""
        return self.in_play and self.verdict in _ORDER

    @property
    def stage(self) -> str:
        if self.app:
            return "decided"
        if not self.is_open:
            return "closed"
        if not self.fit.eligible:
            return "ruled out"
        if self.review:
            return "reviewed"
        if self.read:
            return "promising" if self.read.promoted else "set aside"
        return "to read" if self.job.description else "no description"


@contextmanager
def open_session(settings: Settings) -> Iterator[Session]:
    engine = make_engine(settings)
    try:
        with make_session_factory(engine)() as session:
            yield session
    finally:
        engine.dispose()


def _hash(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def _advert(job: Job) -> list[Any]:
    """Not the places or experience: other sites add those later, and the rules recheck them."""
    return [job.title, job.description, job.salary_min, job.salary_max]


def _basis(job: Job, search: JobSearch, profile: Profile) -> str:
    """Changes when anything a review was based on changes."""
    return _hash(_advert(job), _aim(search), dump_profile(profile))


def _aim(search: JobSearch) -> dict[str, Any]:
    """What a reading judges. Place, pay, job type and exclusions are rules, rerun for free."""
    return search.model_dump(mode="json", include={"roles", "seniority", "skills", "industries"})


def _read_basis(job: Job, search: JobSearch, profile: Profile) -> str:
    plain = search.model_copy(update={"request": "", "notes": None})
    return _hash(_advert(job), _aim(search), candidate_brief(profile, plain))


def _overlap(a: str, b: str) -> float:
    x, y = set(tokens(a)), set(tokens(b))
    return len(x & y) / len(x | y) if x | y else 0.0


def _learn(entries: list[Entry]) -> None:
    """Nudge undecided jobs by what the user kept and passed on."""
    decided = [e for e in entries if e.app]
    liked = [e.job.title for e in decided if e.app.status in tracker.LIKED]
    passed = [e.job.title for e in decided if e.app.reason in ("role", "level")]
    companies = {e.job.company.casefold() for e in decided if e.app.reason == "company"}
    for entry in entries:
        if entry.app:
            continue
        title = entry.job.title
        up = max((_overlap(title, t) for t in liked), default=0)
        down = max((_overlap(title, t) for t in passed), default=0)
        entry.fit.score = round(entry.fit.score + 0.08 * up - 0.15 * down, 4)
        if entry.job.company.casefold() in companies:
            entry.fit.ruled_out.append("you passed on this company before")


def load_entries(
    settings: Settings, session: Session, today: date | None = None
) -> tuple[list[Entry], Profile | None]:
    """Every recent or tracked job, judged against its best-fitting active search."""
    searches = [s for s in load_searches(settings) if s.active]
    profile, _ = load_profile(settings)
    apps = tracker.applications(session)
    recent = Job.postings.any(JobPosting.last_seen >= utcnow() - SEEN_WITHIN)
    jobs = list(session.scalars(select(Job).where(recent | Job.id.in_(list(apps)))))
    if not searches:
        return [], profile
    skills = profile_skills(profile)
    best: dict[int, Entry] = {}
    for search in searches:
        near = embeddings.similarities(session, embeddings.candidate_text(profile, search), jobs)
        for job in jobs:
            fit = evaluate(job, search, skills, near.get(job.id), today)
            old = best.get(job.id)
            if old is None or (fit.eligible, fit.score) > (old.fit.eligible, old.fit.score):
                best[job.id] = Entry(job, fit, search, apps.get(job.id))
    entries = list(best.values())
    _learn(entries)
    if since := last_search_start(session):
        for entry in entries:
            entry.is_new = entry.job.first_seen.replace(tzinfo=UTC) >= since
    if profile:
        reviews = {r.job_id: r for r in session.scalars(select(Review))}
        reads = {r.job_id: r for r in session.scalars(select(QuickReadRow))}
        for entry in entries:
            seen = reads.get(entry.job.id)
            if seen and seen.basis == _read_basis(entry.job, entry.search, profile):
                entry.read = QuickRead.model_validate(seen.content)
            row = reviews.get(entry.job.id)
            if row and row.basis == _basis(entry.job, entry.search, profile):
                entry.review = JobReview.model_validate(row.content)
                entry.result = _verdict(entry, entry.review)
    return entries, profile


def _verdict(entry: Entry, review: JobReview) -> dict[str, Any]:
    return verdict(
        review, wishes(entry.fit)[0], entry.fit.blockers, [*entry.fit.ruled_out, *entry.fit.against]
    )


def _rank(entry: Entry) -> tuple:
    return _ORDER[entry.verdict], -entry.result["score"], -entry.fit.score, entry.job.id


def today_list(entries: list[Entry], size: int) -> list[Entry]:
    return sorted((e for e in entries if e.for_today), key=_rank)[:size]


def to_read(entries: list[Entry]) -> list[Entry]:
    """Every job still in play that nobody has read, likeliest first."""
    return sorted((e for e in entries if e.stage == "to read"), key=lambda e: -e.fit.score)


def _within(entries: list[Entry], where: list[str] | None) -> list[Entry]:
    wanted = JobFilter(where=where or [])
    return [e for e in entries if wanted.allows(e)]


def to_review(entries: list[Entry], top: int, where: list[str] | None = None) -> list[Entry]:
    """The best `top` jobs after the quick read, less those already reviewed.

    Asking for certain places goes beyond that: the best `top` unreviewed jobs there.
    """
    best = [e for e in entries if e.in_play and e.read and e.read.promoted]
    best.sort(key=lambda e: (-e.read.points, -e.fit.score, e.job.id))
    if where:
        return [e for e in _within(best, where) if e.review is None][:top]
    return [e for e in best[:top] if e.review is None]


def progress(settings: Settings, entries: list[Entry]) -> dict[str, int]:
    stages = Counter(e.stage for e in entries)
    return {
        "stored": len(entries),
        **{s.replace(" ", "_"): n for s, n in sorted(stages.items())},
        "worth_a_look": sum(e.for_today for e in entries),
        "waiting_for_full_review": len(to_review(entries, settings.shortlist.full_reviews)),
    }


def refresh(settings: Settings, embedder: embeddings.Embedder | None = None) -> int:
    """Compute the text similarities the shortlist uses. Works offline after the first run."""
    with open_session(settings) as session:
        searches = [s for s in load_searches(settings) if s.active]
        profile, _ = load_profile(settings)
        jobs = list(session.scalars(select(Job)))
        if not jobs or not searches:
            return 0
        texts = [embeddings.candidate_text(profile, s) for s in searches]
        texts += [embeddings.job_text(j) for j in jobs]
        return embeddings.update_embeddings(settings, session, texts, embedder)


def entry_dict(entry: Entry) -> dict[str, Any]:
    out = summary(entry.job)
    out["urls"] = open_urls(entry.job)
    out |= {
        "search_id": entry.search.id,
        "stage": entry.stage,
        "new": entry.is_new,
        "still_open": entry.job.check_result,
        "verdict": entry.verdict,
        "matched_skills": entry.fit.skills[:12],
        "against": entry.fit.objections,
        "unknown": entry.fit.unknown,
    }
    if entry.result:
        out |= {"score": entry.result["score"], "confidence": entry.result["confidence"]}
        out |= {"summary": entry.review.summary, "gaps": entry.review.gaps}
    if entry.app:
        out["application"] = tracker.as_dict(entry.app)
    return {k: v for k, v in out.items() if v}


def get_shortlist(
    settings: Settings, limit: int | None = None, where: list[str] | None = None
) -> dict[str, Any]:
    with open_session(settings) as session:
        entries, _ = load_entries(settings, session)
        shown = today_list(_within(entries, where), limit or settings.shortlist.size)
        return {
            "jobs": [entry_dict(e) for e in shown],
            "progress": progress(settings, entries),
        }


def quick_read_queue(
    settings: Settings,
    limit: int = 30,
    where: list[str] | None = None,
    skip: Collection[int] = (),
) -> dict[str, Any]:
    """Short extracts of the jobs nobody has read, for one search at a time."""
    refresh(settings)
    with open_session(settings) as session:
        entries, profile = load_entries(settings, session)
        if profile is None:
            return {"error": "There is no profile yet. Build it first (save_profile)."}
        waiting = [e for e in to_read(_within(entries, where)) if e.job.id not in skip]
        if not waiting:
            return {"jobs": [], "left_after_these": 0}
        search = waiting[0].search
        chosen = [e for e in waiting if e.search.id == search.id][:limit]
        return {
            "candidate": candidate_brief(profile, search),
            "jobs": [{"job_id": e.job.id, "text": extract(e.job)} for e in chosen],
            "left_after_these": len(waiting) - len(chosen),
        }


def save_quick_reads(settings: Settings, reads: list[QuickRead]) -> dict[str, Any]:
    saved, promising, errors = 0, 0, []
    with open_session(settings) as session:
        entries, profile = load_entries(settings, session)
        if profile is None:
            return {"saved": 0, "errors": ["There is no profile yet."]}
        by_id = {e.job.id: e for e in entries}
        for read in reads:
            entry = by_id.get(read.job_id)
            if entry is None or not entry.job.description:
                errors.append(f"job {read.job_id}: not among the jobs to read.")
                continue
            brief = candidate_brief(profile, entry.search)
            read, problems = check_quick_read(read, entry.job, brief)
            if problems:
                errors += problems
                continue
            session.merge(
                QuickReadRow(
                    job_id=read.job_id,
                    basis=_read_basis(entry.job, entry.search, profile),
                    content=read.model_dump(mode="json"),
                    created_at=utcnow(),
                )
            )
            saved += 1
            promising += read.promoted
        session.commit()
    return {"saved": saved, "promising": promising, "errors": errors}


def review_queue(
    settings: Settings,
    limit: int = 5,
    where: list[str] | None = None,
    skip: Collection[int] = (),
) -> dict[str, Any]:
    """What Claude needs for a full review of the best jobs after the quick read."""
    with open_session(settings) as session:
        entries, profile = load_entries(settings, session)
        if profile is None:
            return {"error": "There is no profile yet. Build it first (save_profile)."}
        ready = to_review(entries, settings.shortlist.full_reviews, where)
        ready = [e for e in ready if e.job.id not in skip]
        chosen = ready[:limit]
        searches = {e.search.id: e.search for e in chosen}
        out: dict[str, Any] = {
            "left_after_these": len(ready) - len(chosen),
            "waiting_for_quick_read": len(to_read(entries)),
        }
        if not chosen:
            return out | {"jobs": []}
        return out | {
            "jobs": [
                {
                    "job_id": e.job.id,
                    "search_id": e.search.id,
                    "posting": job_facts(e.job)[:POSTING_LIMIT],
                    "posting_cut_short": len(job_facts(e.job)) > POSTING_LIMIT,
                    "checks": [*e.fit.against, *e.fit.unknown],
                    "level": e.fit.level.note,
                }
                for e in chosen
            ],
            "searches": [dump_search(s) for s in searches.values()],
            "profile": profile_brief(profile),
        }


def profile_brief(profile: Profile) -> dict[str, Any]:
    """The profile without its evidence quotes, which are long and already checked."""

    def prune(node: Any) -> Any:
        if isinstance(node, dict):
            return {k: prune(v) for k, v in node.items() if k not in ("evidence", "conflicts")}
        return [prune(v) for v in node] if isinstance(node, list) else node

    brief = prune(dump_profile(profile))
    for private in ("email", "phone", "links"):
        brief["basics"].pop(private, None)
    return brief


def save_reviews(settings: Settings, reviews: list[JobReview]) -> dict[str, Any]:
    """Check each review and store the good ones; one bad review does not block the rest."""
    saved, errors = [], []
    with open_session(settings) as session:
        entries, profile = load_entries(settings, session)
        if profile is None:
            return {"saved": [], "errors": ["There is no profile yet."]}
        by_id = {e.job.id: e for e in entries}
        for review in reviews:
            entry = by_id.get(review.job_id)
            if entry is None:
                errors.append(f"job {review.job_id}: not found among the current jobs.")
                continue
            if problems := check_review(review, entry.job, profile, entry.search):
                errors += problems
                continue
            session.merge(
                Review(
                    job_id=review.job_id,
                    search_id=entry.search.id,
                    basis=_basis(entry.job, entry.search, profile),
                    content=review.model_dump(mode="json"),
                    created_at=utcnow(),
                )
            )
            result = _verdict(entry, review)
            saved.append({"job_id": review.job_id, "title": entry.job.title, **result})
        session.commit()
    return {"saved": saved, "errors": errors}


def update_application(settings: Settings, job_id: int, status: str, **fields: Any) -> dict:
    with open_session(settings) as session:
        app = tracker.set_status(
            session, job_id, status, follow_up_days=settings.shortlist.follow_up_days, **fields
        )
        return {"job_id": job_id, **tracker.as_dict(app)}


def list_applications(settings: Settings, today: date | None = None) -> dict[str, Any]:
    today = today or date.today()
    with open_session(settings) as session:
        rows = [
            {"job_id": i, "title": j.title, "company": j.company, **tracker.as_dict(a)}
            for i, a in tracker.applications(session).items()
            if a.status != "not_interested" and (j := session.get(Job, i))
        ]
        due = [r for r in rows if r.get("follow_up_on", "9999") <= today.isoformat()]
        return {
            "applications": rows,
            "follow_up_due": [r["job_id"] for r in due],
            "shortlist_quality": tracker.shortlist_quality(session),
        }


def change_search(settings: Settings, search: JobSearch) -> dict[str, Any]:
    """Save a search and say what it did to finished readings, before anything is read again."""

    def done() -> set[int]:
        with open_session(settings) as session:
            return {e.job.id for e in load_entries(settings, session)[0] if e.read or e.review}

    before = done()
    result = save_search(settings, search)
    lost = len(before - done())
    if before:
        result["readings"] = {"kept": len(before) - lost, "to_repeat": lost}
    return result


def _keeping_readings[T](settings: Settings, change: Callable[[], T]) -> T:
    """Change the profile without expiring readings: a small change is not worth rereading."""
    with open_session(settings) as session:
        entries, _ = load_entries(settings, session)
        reads = {e.job.id for e in entries if e.read}
        reviews = {e.job.id for e in entries if e.review}
    result = change()
    with open_session(settings) as session:
        entries, profile = load_entries(settings, session)
        for e in entries:
            if e.job.id in reads:
                row = session.get(QuickReadRow, e.job.id)
                row.basis = _read_basis(e.job, e.search, profile)
            if e.job.id in reviews:
                session.get(Review, e.job.id).basis = _basis(e.job, e.search, profile)
        session.commit()
    return result


def add_answers(settings: Settings, facts: list[Fact], lacks: list[str]) -> dict[str, Any]:
    """Save the user's answers to questions about their skills."""
    return _keeping_readings(settings, lambda: profile_store.add_answers(settings, facts, lacks))


def edit_profile(settings: Settings, change: Callable[[Profile], None]) -> None:
    """Save the user's own edit from the page."""
    _keeping_readings(settings, lambda: profile_store.edit_profile(settings, change))


def backup(settings: Settings) -> Path:
    """A consistent copy of the database, including changes not yet folded into the main file."""
    folder = settings.data_dir / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"getajob-{utcnow():%Y%m%d-%H%M%S-%f}.db"
    source, copy = sqlite3.connect(settings.db_path), sqlite3.connect(target)
    try:
        with copy:
            source.backup(copy)
        if copy.execute("pragma integrity_check").fetchone()[0] != "ok":
            raise RuntimeError(f"The backup {target} is damaged; nothing was removed.")
    finally:
        source.close()
        copy.close()
    return target


def prune(settings: Settings, apply: bool = False) -> dict[str, Any]:
    """Remove jobs unrelated to every saved search. Jobs the user decided on are always kept."""
    searches = load_searches(settings)
    if not searches:
        raise SearchError("No saved searches, so there is nothing to compare the jobs with.")
    with open_session(settings) as session:
        keep = set(session.scalars(select(Application.job_id)))
        keep |= set(session.scalars(select(Review.job_id)))
        keep |= set(session.scalars(select(DraftRow.job_id)))
        jobs = list(session.scalars(select(Job)))
        drop = [
            j
            for j in jobs
            if j.id not in keep
            and not plausible(j.title, j.locations, j.work_mode, searches, j.employment_types)
        ]
        report: dict[str, Any] = {
            "stored": len(jobs),
            "unrelated": len(drop),
            "examples": [f"{j.title} ({j.company})" for j in drop[:: max(1, len(drop) // 10)]][:10],
            "removed": False,
        }
        if apply and drop:
            report["backup"] = str(backup(settings))
            ids = [j.id for j in drop]
            session.expunge_all()
            for i in range(0, len(ids), 500):
                part = ids[i : i + 500]
                session.execute(delete(QuickReadRow).where(QuickReadRow.job_id.in_(part)))
                session.execute(delete(JobPosting).where(JobPosting.job_id.in_(part)))
                session.execute(delete(Job).where(Job.id.in_(part)))
            session.commit()
            report["removed"] = True
        return report
