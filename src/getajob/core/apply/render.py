"""The approved draft as plain, single-column documents that hiring software can read."""

from __future__ import annotations

import html
from io import BytesIO
from pathlib import Path

import pymupdf
from docx import Document
from docx.shared import Pt

from getajob.core.apply.draft import Draft
from getajob.core.profile.schema import Basics, Experience, Profile, Project

Block = tuple[str, str, str]  # kind, main text, lighter text after it
_PAGE = pymupdf.paper_rect("a4")
_FRAME = _PAGE + (45, 40, -45, -40)


def _joined(*parts: str | None, by: str = ", ") -> str:
    return by.join(p for p in parts if p)


def _short(link: str) -> str:
    return link.removeprefix("https://").removeprefix("http://").removeprefix("www.").rstrip("/")


def _header(basics: Basics) -> list[Block]:
    contact = _joined(
        basics.email, basics.phone, basics.location, *map(_short, basics.links), by="  |  "
    )
    return [("name", basics.name, ""), ("contact", contact, "")]


def resume_blocks(draft: Draft, profile: Profile, originals: set[str] = frozenset()) -> list[Block]:
    """``originals`` are the line ids whose new wording the user turned down."""

    def lines(entry: Experience | Project, chosen: dict) -> list[Block]:
        own = {b.id: b.text for b in entry.bullets}
        if entry.id not in chosen or not chosen[entry.id].lines:
            return [("li", text, "") for text in own.values()]
        return [
            ("li", x.text if x.text and x.id not in originals else own[x.id], "")
            for x in chosen[entry.id].lines
        ]

    blocks = _header(profile.basics)
    skills = {s.id: s for s in profile.skills}
    groups: dict[str, list[str]] = {}
    for skill in (skills[i] for i in draft.skills):
        groups.setdefault(skill.category or "", []).append(skill.name)
    blocks.append(("h", "Skills", ""))
    blocks += [("p", f"{k}: " if k else "", ", ".join(v)) for k, v in groups.items()]

    if profile.experience:
        blocks.append(("h", "Experience", ""))
        chosen = {e.id: e for e in draft.experience}
        for job in profile.experience:  # all of them, in the user's order: no hidden gaps
            dates = _joined(job.start, job.end, by=" - ")
            where = _joined(job.company, job.location)
            blocks.append(("entry", job.title, _joined(where, dates, by="  |  ")))
            blocks += lines(job, chosen)
    if draft.projects:
        blocks.append(("h", "Projects", ""))
        chosen = {e.id: e for e in draft.projects}
        owned = {p.id: p for p in profile.projects}
        for project in (owned[e.id] for e in draft.projects):
            more = _joined(
                ", ".join(project.tech), project.date, *map(_short, project.links[:1]), by="  |  "
            )
            blocks.append(("entry", project.name, more))
            blocks += lines(project, chosen) or [("li", project.summary or "", "")]
    if profile.education:
        blocks.append(("h", "Education", ""))
        for e in profile.education:
            dates = _joined(e.start, e.end, by=" - ")
            more = _joined(_joined(e.institution, e.location), dates, e.score, by="  |  ")
            blocks.append(("entry", e.degree or "", more))
    if profile.achievements:
        blocks.append(("h", "Achievements", ""))
        blocks += [("li", _joined(a.text, a.date, by=" | "), "") for a in profile.achievements]
    return [b for b in blocks if b[1] or b[2]]


def letter_text(draft: Draft, profile: Profile, company: str) -> str:
    body = "\n\n".join(c.text for c in draft.letter)
    return f"Dear hiring team at {company},\n\n{body}\n\nRegards,\n{profile.basics.name}"


def letter_blocks(text: str, profile: Profile) -> list[Block]:
    return _header(profile.basics) + [
        ("para", part.strip(), "") for part in text.replace("\r\n", "\n").split("\n\n") if part
    ]


def _html(blocks: list[Block]) -> str:
    tags = {"name": "h1", "h": "h2", "li": "li"}
    out, in_list = [], False
    for kind, main, more in blocks:
        if (kind == "li") != in_list:
            out.append("</ul>" if in_list else "<ul>")
            in_list = not in_list
        main = html.escape(main).replace("\n", "<br>")
        if kind in ("entry", "p") and main:
            main = f"<b>{main}</b>" + ("&nbsp; " if kind == "entry" and more else "")
        tag = tags.get(kind, "p")
        out.append(f'<{tag} class="{kind}">{main}{html.escape(more)}</{tag}>')
    return "".join(out) + ("</ul>" if in_list else "")


def _css(size: float) -> str:
    return f"""
    body {{ font-family: sans-serif; font-size: {size}pt; line-height: 1.25; }}
    h1 {{ font-size: {size * 1.8}pt; margin: 0; }}
    h2 {{ font-size: {size * 1.2}pt; margin: {size * 0.8}pt 0 2pt 0; }}
    p {{ margin: 0 0 2pt 0; }} p.entry {{ margin-top: 4pt; }} p.para {{ margin: {size}pt 0 0 0; }}
    ul {{ margin: 0; padding-left: 12pt; }} li {{ margin: 0 0 1pt 0; }}
    """


def _pdf(blocks: list[Block], size: float) -> tuple[bytes, int]:
    story, out, pages = pymupdf.Story(_html(blocks), user_css=_css(size)), BytesIO(), 0
    writer = pymupdf.DocumentWriter(out)
    more = 1
    while more and pages < 10:
        device = writer.begin_page(_PAGE)
        more, _ = story.place(_FRAME)
        story.draw(device)
        writer.end_page()
        pages += 1
    writer.close()
    return out.getvalue(), pages


def write_pdf(path: Path, blocks: list[Block]) -> int:
    """One page if it fits at a readable size, otherwise as many as it needs."""
    for size in (10.5, 10, 9.5, 9):
        data, pages = _pdf(blocks, size)
        if pages == 1:
            break
    else:
        data, pages = _pdf(blocks, 10)
    path.write_bytes(data)
    return pages


def write_docx(path: Path, blocks: list[Block]) -> None:
    doc = Document()
    doc.styles["Normal"].font.name = "Calibri"
    doc.styles["Normal"].font.size = Pt(10.5)
    for section in doc.sections:
        section.left_margin = section.right_margin = Pt(45)
        section.top_margin = section.bottom_margin = Pt(40)
    styles = {"name": "Title", "h": "Heading 1", "li": "List Bullet"}
    for kind, main, more in blocks:
        paragraph = doc.add_paragraph(style=styles.get(kind))
        paragraph.paragraph_format.space_after = Pt(8 if kind == "para" else 2)
        run = paragraph.add_run(main + ("  " if kind == "entry" and more else ""))
        if kind in ("entry", "p"):
            run.bold = True
        paragraph.add_run(more)
    doc.save(path)
