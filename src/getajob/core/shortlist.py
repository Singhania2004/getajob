"""From everything fetched to the few jobs worth the user's time."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from getajob.config import Settings
from getajob.core import tracker
from getajob.core.db import make_engine, make_session_factory
from getajob.core.jobs.listing import open_urls, summary
from getajob.core.jobs.models import Application, Job, JobPosting, Review, utcnow
from getajob.core.jobs.store import tokens
from getajob.core.match import embeddings
from getajob.core.match.fit import Fit, evaluate, plausible, profile_skills, title_match
from getajob.core.match.review import JobReview, check_review, job_facts, verdict
from getajob.core.profile.schema import Profile
from getajob.core.profile.store import dump_profile, load_profile
from getajob.core.search.schema import JobSearch
from getajob.core.search.store import SearchError, dump_search, load_searches

POSTING_LIMIT = 15_000
SEEN_WITHIN = timedelta(days=30)
_ORDER = {"apply": 0, "maybe": 1, None: 2, "skip": 3}


@dataclass
class Entry:
    job: Job
    fit: Fit
    search: JobSearch
    app: Application | None = None
    review: JobReview | None = None
    result: dict[str, Any] | None = None  # verdict, score, confidence

    @property
    def verdict(self) -> str | None:
        return self.result["verdict"] if self.result else None

    @property
    def is_open(self) -> bool:
        return any(p.closed_at is None for p in self.job.postings)

    @property
    def for_today(self) -> bool:
        return self.is_open and not self.app and self.fit.shortlisted and self.verdict != "skip"


@contextmanager
def open_session(settings: Settings) -> Iterator[Session]:
    engine = make_engine(settings)
    try:
        with make_session_factory(engine)() as session:
            yield session
    finally:
        engine.dispose()


def _basis(job: Job, search: JobSearch, profile: Profile) -> str:
    """Changes when anything a review was based on changes."""
    facts = [job.title, job.company, job.locations, job.experience, job.description]
    facts += [job.salary_min, job.salary_max]
    parts = [facts, dump_search(search), dump_profile(profile)]
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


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
            entry.fit.against.append("you passed on this company before")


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
        close = [j for j in jobs if title_match(j.title, search.roles) > 0.5]
        near = embeddings.similarities(session, embeddings.candidate_text(profile, search), close)
        for job in jobs:
            fit = evaluate(job, search, skills, near.get(job.id), today)
            old = best.get(job.id)
            if old is None or (fit.shortlisted, fit.score) > (old.fit.shortlisted, old.fit.score):
                best[job.id] = Entry(job, fit, search, apps.get(job.id))
    entries = list(best.values())
    _learn(entries)
    if profile:
        reviews = {r.job_id: r for r in session.scalars(select(Review))}
        for entry in entries:
            row = reviews.get(entry.job.id)
            if row and row.basis == _basis(entry.job, entry.search, profile):
                entry.review = JobReview.model_validate(row.content)
                entry.result = verdict(entry.review, entry.fit.blockers, entry.fit.against)
    return entries, profile


def _rank(entry: Entry) -> tuple:
    score = entry.result["score"] if entry.result else 0
    return _ORDER[entry.verdict], -score, -entry.fit.score, entry.job.id


def today_list(entries: list[Entry], size: int) -> list[Entry]:
    return sorted((e for e in entries if e.for_today), key=_rank)[:size]


def pending(entries: list[Entry]) -> list[Entry]:
    """Shortlisted jobs Claude has not reviewed, or whose basis changed since."""
    waiting = [e for e in entries if e.for_today and e.review is None]
    return sorted(waiting, key=lambda e: -e.fit.score)


def refresh(settings: Settings, embedder: embeddings.Embedder | None = None) -> int:
    """Compute the text similarities the shortlist uses. Works offline after the first run."""
    with open_session(settings) as session:
        searches = [s for s in load_searches(settings) if s.active]
        profile, _ = load_profile(settings)
        roles = [r for s in searches for r in s.roles]
        jobs = [j for j in session.scalars(select(Job)) if title_match(j.title, roles) > 0.5]
        if not jobs:
            return 0
        texts = [embeddings.candidate_text(profile, s) for s in searches]
        texts += [embeddings.job_text(j) for j in jobs]
        return embeddings.update_embeddings(settings, session, texts, embedder)


def entry_dict(entry: Entry) -> dict[str, Any]:
    out = summary(entry.job)
    out["urls"] = open_urls(entry.job)
    out |= {
        "search_id": entry.search.id,
        "verdict": entry.verdict or "not reviewed",
        "matched_skills": entry.fit.skills[:12],
        "against": [*entry.fit.blockers, *entry.fit.against],
        "unknown": entry.fit.unknown,
    }
    if entry.result:
        out |= {"score": entry.result["score"], "confidence": entry.result["confidence"]}
        out |= {"summary": entry.review.summary, "gaps": entry.review.gaps}
    if entry.app:
        out["application"] = tracker.as_dict(entry.app)
    return {k: v for k, v in out.items() if v}


def get_shortlist(settings: Settings, limit: int | None = None) -> dict[str, Any]:
    with open_session(settings) as session:
        entries, _ = load_entries(settings, session)
        shown = today_list(entries, limit or settings.shortlist.size)
        return {
            "jobs": [entry_dict(e) for e in shown],
            "shortlisted": sum(e.for_today for e in entries),
            "stored": len(entries),
            "waiting_for_review": len(pending(entries)),
        }


def review_queue(settings: Settings, limit: int = 5) -> dict[str, Any]:
    """What Claude needs to review the best unreviewed jobs."""
    refresh(settings)
    with open_session(settings) as session:
        entries, profile = load_entries(settings, session)
        if profile is None:
            return {"error": "There is no profile yet. Build it first (save_profile)."}
        waiting = pending(entries)
        ready = [e for e in waiting if e.job.description]
        chosen = ready[:limit]
        searches = {e.search.id: e.search for e in chosen}
        return {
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
            "profile": _profile_brief(profile),
            "left_after_these": len(ready) - len(chosen),
            "no_description_ids": [e.job.id for e in waiting if not e.job.description][:10],
        }


def _profile_brief(profile: Profile) -> dict[str, Any]:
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
            result = verdict(review, entry.fit.blockers, entry.fit.against)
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
        jobs = list(session.scalars(select(Job)))
        drop = [
            j
            for j in jobs
            if j.id not in keep and not plausible(j.title, j.locations, j.work_mode, searches)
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
                session.execute(delete(JobPosting).where(JobPosting.job_id.in_(part)))
                session.execute(delete(Job).where(Job.id.in_(part)))
            session.commit()
            report["removed"] = True
        return report
