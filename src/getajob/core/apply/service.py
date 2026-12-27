"""Drafting, showing and approving the documents for one application. Nothing is ever sent."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from getajob.config import Settings
from getajob.core import shortlist
from getajob.core.apply import render
from getajob.core.apply.draft import Draft, check_draft
from getajob.core.jobs.models import DraftRow, Job, Review, utcnow
from getajob.core.match.review import JobReview, plain_text
from getajob.core.profile.schema import Profile
from getajob.core.profile.store import load_profile

ADVERT_CHARS = 8000
FILES = {
    "resume.pdf": "Resume (PDF)", "resume.docx": "Resume (Word)",
    "letter.pdf": "Cover letter (PDF)", "letter.docx": "Cover letter (Word)",
}  # fmt: skip


class ApplyError(Exception):
    """The draft cannot be used; the message says what to do."""


def _needed(settings: Settings, session: Session, job_id: int) -> tuple[Job, Profile]:
    profile, _ = load_profile(settings)
    if profile is None:
        raise ApplyError("There is no profile yet. Build it first.")
    job = session.get(Job, job_id)
    if job is None:
        raise ApplyError(f"No job with id {job_id}.")
    return job, profile


def _gaps(session: Session, job_id: int) -> list[str]:
    row = session.get(Review, job_id)
    return JobReview.model_validate(row.content).gaps if row else []


def draft_context(settings: Settings, job_id: int) -> dict[str, Any]:
    """Everything needed to draft for one job, and nothing else."""
    with shortlist.open_session(settings) as session:
        job, profile = _needed(settings, session, job_id)
        if not job.description:
            raise ApplyError("This job has no description yet, so there is nothing to tailor to.")
        out = {
            "job_id": job.id,
            "title": job.title,
            "company": job.company,
            "advert": plain_text(job.description)[:ADVERT_CHARS],
            "profile": shortlist.profile_brief(profile),
        }
        if gaps := _gaps(session, job_id):
            out["known_gaps"] = gaps
        return out


def save_draft(settings: Settings, draft: Draft) -> dict[str, Any]:
    """Store a checked draft for the user to approve. It replaces an earlier one."""
    with shortlist.open_session(settings) as session:
        job, profile = _needed(settings, session, draft.job_id)
        if errors := check_draft(draft, job, profile, _gaps(session, job.id)):
            return {"saved": False, "errors": errors}
        row = session.get(DraftRow, job.id) or DraftRow(job_id=job.id)
        row.content = draft.model_dump(mode="json", exclude_none=True)
        row.final, row.approved_at, row.created_at = None, None, utcnow()
        session.add(row)
        session.commit()
        return {
            "saved": True,
            "next": "Ask the user to run `getajob open` and approve it on this page.",
            "page": f"/job/{job.id}/application",
        }


def _changes(draft: Draft, profile: Profile, turned_down: set[str]) -> dict[str, Any]:
    """What differs from the profile, in the user's terms."""
    owned = [*profile.experience, *profile.projects]
    before = {b.id: b.text for e in owned for b in e.bullets}
    names = {e.id: getattr(e, "name", None) or f"{e.title}, {e.company}" for e in owned}
    reworded, dropped = [], []
    for entry in (*draft.experience, *draft.projects):
        for line in entry.lines:
            if line.text and line.text != before[line.id]:
                reworded.append(
                    {
                        "id": line.id, "where": names[entry.id], "before": before[line.id],
                        "after": line.text, "kept": line.id not in turned_down,
                    }
                )  # fmt: skip
        source = next(e for e in owned if e.id == entry.id)
        used = {x.id for x in entry.lines} or {b.id for b in source.bullets}
        dropped += [b.text for b in source.bullets if b.id not in used]
    chosen = {e.id for e in draft.projects}
    return {
        "reworded": reworded,
        "lines_left_out": dropped,
        "projects": [names[e.id] for e in draft.projects],
        "projects_left_out": [p.name for p in profile.projects if p.id not in chosen],
        "skills_left_out": [s.name for s in profile.skills if s.id not in draft.skills],
    }


def view(settings: Settings, job_id: int) -> dict[str, Any] | None:
    """The draft as the user should see it; None if there is none."""
    with shortlist.open_session(settings) as session:
        row = session.get(DraftRow, job_id)
        if row is None:
            return None
        job, profile = _needed(settings, session, job_id)
        draft = Draft.model_validate(row.content)
        out = {"job_id": job.id, "title": job.title, "company": job.company}
        if check_draft(draft, job, profile):
            return out | {"outdated": True}
        final = row.final or {}
        return out | {
            "outdated": False,
            "changes": _changes(draft, profile, set(final.get("originals", []))),
            "letter": final.get("letter") or render.letter_text(draft, profile, job.company),
            "message": final.get("message") or "\n\n".join(c.text for c in draft.message),
            "prep": draft.prep,
            "approved": row.approved_at is not None,
            "pages": final.get("pages"),
            "files": FILES if row.approved_at else {},
        }


def _folder(settings: Settings, job: Job) -> Path:
    name = re.sub(r"[^a-z0-9]+", "-", job.company.lower()).strip("-")[:40]
    return settings.data_dir / "applications" / f"{job.id}-{name}".rstrip("-")


def approve(
    settings: Settings, job_id: int, originals: set[str], letter: str, message: str
) -> dict[str, Any]:
    """Make the files. The user's own edits to the letter and message are taken as they are."""
    if not letter.strip():
        raise ApplyError("The cover letter is empty.")
    with shortlist.open_session(settings) as session:
        job, profile = _needed(settings, session, job_id)
        row = session.get(DraftRow, job_id)
        if row is None:
            raise ApplyError("There is no draft for this job.")
        draft = Draft.model_validate(row.content)
        if check_draft(draft, job, profile):
            raise ApplyError("Your profile or the advert changed. Ask Claude for a new draft.")
        folder = _folder(settings, job)
        folder.mkdir(parents=True, exist_ok=True)
        resume = render.resume_blocks(draft, profile, originals)
        note = render.letter_blocks(letter, profile)
        try:
            pages = render.write_pdf(folder / "resume.pdf", resume)
            render.write_docx(folder / "resume.docx", resume)
            render.write_pdf(folder / "letter.pdf", note)
            render.write_docx(folder / "letter.docx", note)
        except PermissionError as exc:
            raise ApplyError("A file is open in another program. Close it and try again.") from exc
        row.final = {
            "originals": sorted(originals), "letter": letter, "message": message, "pages": pages,
        }  # fmt: skip
        row.approved_at = utcnow()
        session.commit()
        return {"folder": str(folder), "pages": pages}


def approved_file(settings: Settings, job_id: int, kind: str) -> tuple[Path, str] | None:
    """An approved file and the name to download it under."""
    with shortlist.open_session(settings) as session:
        row, job = session.get(DraftRow, job_id), session.get(Job, job_id)
        if kind not in FILES or row is None or job is None or row.approved_at is None:
            return None
        path = _folder(settings, job) / kind
        profile, _ = load_profile(settings)
        who = profile.basics.name if profile else "My"
        label = "Resume" if kind.startswith("resume") else "Cover Letter"
        return (path, f"{who} - {label}{path.suffix}") if path.is_file() else None


def drafted(session: Session) -> set[int]:
    return set(session.scalars(select(DraftRow.job_id)))
