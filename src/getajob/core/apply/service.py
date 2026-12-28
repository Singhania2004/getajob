"""Drafting an application, making its files and changing them. Nothing is ever sent."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from getajob.config import Settings
from getajob.core import shortlist
from getajob.core.apply import render
from getajob.core.apply.draft import Draft, borrowed_lines, check_draft, lacked
from getajob.core.jobs.models import DraftRow, Job, Review, utcnow
from getajob.core.match.review import JobReview, plain_text
from getajob.core.profile.ingest import IngestError, find_resume, load_sources
from getajob.core.profile.schema import Profile
from getajob.core.profile.store import load_profile

ADVERT_CHARS = 8000
MAX_SKILLS = 18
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
    """Store a checked draft and make its files. It replaces an earlier one."""
    with shortlist.open_session(settings) as session:
        job, profile = _needed(settings, session, draft.job_id)
        errors = check_draft(draft, job, profile, _gaps(session, job.id))
        if not draft.needs:
            errors.append("needs: list what the advert asks for, so the resume can answer it.")
        if len(draft.skills) > MAX_SKILLS:
            errors.append(f"skills: keep the {MAX_SKILLS} most relevant for this job.")
        if errors:
            return {"saved": False, "errors": errors}
        row = session.get(DraftRow, job.id) or DraftRow(job_id=job.id)
        row.content = draft.model_dump(mode="json", exclude_none=True)
        row.final, row.approved_at, row.created_at = None, None, utcnow()
        session.add(row)
        session.commit()
        borrowed = borrowed_lines(draft, profile)
        letter = render.letter_text(draft, profile, job.company)
        message = "\n\n".join(c.text for c in draft.message)
        out = {"saved": True, "page": f"/job/{job.id}/application"}
        try:
            made = _make(settings, session, row, borrowed, letter, message)
        except ApplyError as exc:
            return out | {"files_error": str(exc)}
        needs = _needs(draft, profile, set(row.final["dropped"]))
        return (
            out
            | made
            | {
                "shown": [n["need"] for n in needs if n["state"] == "shown"],
                "left_out": [n["need"] for n in needs if n["state"] == "left out"],
                "ask_the_user": [n["question"] for n in needs if n["state"] == "missing"],
                "lines_to_confirm": len(borrowed),
            }
        )


def _needs(draft: Draft, profile: Profile, dropped: set[str]) -> list[dict[str, Any]]:
    """Each requirement: shown on the resume, known but left out, or missing."""
    printed = {i.id for i in (*profile.experience, *profile.education, *profile.achievements)}
    printed |= {*draft.skills, *(e.id for e in draft.projects)} - dropped
    projects = [p for p in profile.projects if p.id in printed]
    for entry in (*profile.experience, *projects):
        printed |= {i for i, _ in render.shown_lines(entry, draft, set(), dropped)}
    names = {}
    for item in profile.items():
        label = getattr(item, "name", None) or getattr(item, "text", None)
        names[item.id] = label or getattr(item, "title", None) or getattr(item, "degree", "")
    out = []
    for n in draft.needs:
        on_page = [i for i in n.profile_ids if i in printed]
        state = "shown" if on_page else "left out" if n.profile_ids else "missing"
        if state == "missing" and lacked(n.need, profile):
            state = "lacking"
        where = [names[i] for i in on_page or n.profile_ids]
        out.append({"need": n.need, "state": state, "where": where, "question": n.question})
    return out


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
        borrowed = borrowed_lines(draft, profile)
        dropped = set(final.get("dropped", []))
        folder = _folder(settings, job)
        files = {k: v for k, v in FILES.items() if (folder / _file_name(profile, k)).is_file()}
        texts = {i.id: getattr(i, "text", None) or getattr(i, "name", "") for i in profile.items()}
        return out | {
            "outdated": False,
            "changes": _changes(draft, profile, set(final.get("originals", borrowed))),
            "borrowed": borrowed,
            "needs": _needs(draft, profile, dropped),
            "dropped": [texts[i] for i in dropped if i in texts],
            "problems": final.get("problems", []),
            "letter": final.get("letter") or render.letter_text(draft, profile, job.company),
            "message": final.get("message") or "\n\n".join(c.text for c in draft.message),
            "prep": draft.prep,
            "pages": final.get("pages", 0) if "resume.pdf" in files else 0,
            "files": files,
            "folder": str(folder),
        }


def _file_name(profile: Profile, kind: str) -> str:
    """What an employer sees, so it carries the user's name."""
    who = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", profile.basics.name).strip(" .") or "My"
    label = "Resume" if kind.startswith("resume") else "Cover Letter"
    return f"{who} - {label}{Path(kind).suffix}"


def _own_resume(settings: Settings) -> tuple[list[str], int]:
    """The section order and length of the user's own resume, which the new one follows."""
    order, pages = render.section_order(load_sources(settings).get("resume", "")), 1
    try:
        path = find_resume(settings)
        if path.suffix.lower() == ".pdf":
            pages = min(2, len(render.pymupdf.open(path)))
    except (IngestError, OSError, RuntimeError):
        pass
    return order, pages


def _make(
    settings: Settings, session: Session, row: DraftRow, originals: set[str], letter: str,
    message: str,
) -> dict[str, Any]:  # fmt: skip
    """Write all four files, then read them back to check them."""
    job, profile = _needed(settings, session, row.job_id)
    draft = Draft.model_validate(row.content)
    order, max_pages = _own_resume(settings)
    who = profile.basics.name
    resume = render.fit_resume(draft, profile, originals, order, max_pages)
    note = render.letter_blocks(letter, profile)
    note_pdf, _ = render.make_pdf(note, 10.5, f"{who} - Cover Letter", who)
    folder = _folder(settings, job)
    writers: dict[str, tuple[list, Callable[[Path], Any]]] = {
        "resume.pdf": (resume.blocks, lambda p: p.write_bytes(resume.pdf)),
        "resume.docx": (
            resume.blocks,
            lambda p: render.write_docx(p, resume.blocks, resume.size, f"{who} - Resume", who),
        ),
        "letter.pdf": (note, lambda p: p.write_bytes(note_pdf)),
        "letter.docx": (
            note, lambda p: render.write_docx(p, note, 10.5, f"{who} - Cover Letter", who),
        ),
    }  # fmt: skip
    found: list[str] = []
    try:
        folder.mkdir(parents=True, exist_ok=True)
        for kind, (blocks, write) in writers.items():
            path = folder / _file_name(profile, kind)
            write(path)
            found += render.problems(path, blocks)
    except PermissionError as exc:
        raise ApplyError("A file is open in another program. Close it and try again.") from exc
    if resume.pages > max_pages:
        found.append(f"The resume needs {resume.pages} pages.")
    row.final = {
        "originals": sorted(originals), "letter": letter, "message": message,
        "pages": resume.pages, "dropped": resume.dropped, "problems": found,
    }  # fmt: skip
    session.commit()
    return {
        "folder": str(folder),
        "files": [_file_name(profile, k) for k in writers],
        "pages": resume.pages,
        "lines_dropped_to_fit": len(resume.dropped),
        "problems": found,
    }


def _folder(settings: Settings, job: Job) -> Path:
    name = re.sub(r"[^a-z0-9]+", "-", job.company.lower()).strip("-")[:40]
    return settings.data_dir / "applications" / f"{job.id}-{name}".rstrip("-")


def remake(
    settings: Settings, job_id: int, originals: set[str], letter: str, message: str
) -> dict[str, Any]:
    """Make the files again. The user's own edits to letter and message are taken as they are."""
    if not letter.strip():
        raise ApplyError("The cover letter is empty.")
    with shortlist.open_session(settings) as session:
        job, profile = _needed(settings, session, job_id)
        row = session.get(DraftRow, job_id)
        if row is None:
            raise ApplyError("There is no draft for this job.")
        if check_draft(Draft.model_validate(row.content), job, profile):
            raise ApplyError("Your profile or the advert changed. Ask Claude for a new draft.")
        row.approved_at = utcnow()
        return _make(settings, session, row, originals, letter, message)


def made_file(settings: Settings, job_id: int, kind: str) -> Path | None:
    if kind not in FILES:
        return None
    with shortlist.open_session(settings) as session:
        if session.get(DraftRow, job_id) is None:
            return None
        job, profile = _needed(settings, session, job_id)
        path = _folder(settings, job) / _file_name(profile, kind)
        return path if path.is_file() else None


def drafted(session: Session) -> set[int]:
    return set(session.scalars(select(DraftRow.job_id)))
