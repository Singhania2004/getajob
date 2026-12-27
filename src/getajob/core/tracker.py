"""The user's decisions about jobs, and how their applications are going."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Literal, get_args

from sqlalchemy import select
from sqlalchemy.orm import Session

from getajob.core.jobs.models import Application, ApplicationEvent, Job, utcnow

Status = Literal[
    "saved", "applied", "interviewing", "offer", "rejected", "withdrawn", "not_interested"
]
Reason = Literal["role", "level", "company", "location", "pay", "closed", "other"]
STATUSES: tuple[str, ...] = get_args(Status)
REASONS: tuple[str, ...] = get_args(Reason)
IN_PROGRESS = ("applied", "interviewing")
LIKED = ("saved", "applied", "interviewing", "offer", "rejected", "withdrawn")


class TrackerError(Exception):
    """The change was not made; the message says why."""


def set_status(
    session: Session,
    job_id: int,
    status: str,
    *,
    reason: str | None = None,
    note: str | None = None,
    applied_on: date | None = None,
    follow_up_on: date | None = None,
    follow_up_days: int = 7,
    shown_rank: int | None = None,
    today: date | None = None,
) -> Application:
    if status not in STATUSES:
        raise TrackerError(f"Unknown status {status!r}. Use one of {list(STATUSES)}.")
    if reason and reason not in REASONS:
        raise TrackerError(f"Unknown reason {reason!r}. Use one of {list(REASONS)}.")
    if session.get(Job, job_id) is None:
        raise TrackerError(f"No job with id {job_id}.")
    today = today or date.today()
    app = session.get(Application, job_id)
    if app is None:
        app = Application(job_id=job_id, status=status, shown_rank=shown_rank)
        session.add(app)
    changed = app.status != status
    app.status = status
    app.reason = reason if status == "not_interested" else None
    app.note = note if note is not None else app.note
    app.updated_at = utcnow()
    if status in (*IN_PROGRESS, "offer", "rejected"):
        app.applied_on = applied_on or app.applied_on or today
    if status not in IN_PROGRESS:
        app.follow_up_on = follow_up_on
    elif follow_up_on or changed or app.follow_up_on is None:
        app.follow_up_on = follow_up_on or today + timedelta(days=follow_up_days)
    session.add(ApplicationEvent(job_id=job_id, status=status, note=note or reason))
    session.commit()
    return app


def followed_up(session: Session, job_id: int, days: int, today: date | None = None) -> None:
    """The user contacted them: remind again later."""
    app = session.get(Application, job_id)
    if app is None:
        raise TrackerError(f"Job {job_id} is not being tracked.")
    app.follow_up_on = (today or date.today()) + timedelta(days=days)
    session.add(ApplicationEvent(job_id=job_id, status=app.status, note="followed up"))
    session.commit()


def clear(session: Session, job_id: int) -> None:
    """Undo: the job goes back to being undecided. The history keeps a trace."""
    if app := session.get(Application, job_id):
        session.delete(app)
        session.add(ApplicationEvent(job_id=job_id, status="cleared"))
        session.commit()


def applications(session: Session) -> dict[int, Application]:
    return {a.job_id: a for a in session.scalars(select(Application))}


def as_dict(app: Application) -> dict[str, Any]:
    fields = {
        "status": app.status,
        "reason": app.reason,
        "note": app.note,
        "applied_on": app.applied_on.isoformat() if app.applied_on else None,
        "follow_up_on": app.follow_up_on.isoformat() if app.follow_up_on else None,
    }
    return {k: v for k, v in fields.items() if v}


def shortlist_quality(session: Session, top: int = 10) -> dict[str, int]:
    """Of the jobs decided from the first places of Today, how many were worth considering?"""
    rows = list(session.scalars(select(Application).where(Application.shown_rank <= top)))
    # An advert that had already closed says nothing about how well the job matched.
    rows = [a for a in rows if a.reason != "closed"]
    return {"decided": len(rows), "kept": sum(a.status in LIKED for a in rows)}
