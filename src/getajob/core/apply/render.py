"""One set of blocks, written as PDF and Word, and read back to prove that nothing got lost."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import pymupdf
import typst
from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_TAB_ALIGNMENT
from docx.opc.constants import RELATIONSHIP_TYPE
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt, RGBColor

from getajob.core.apply.draft import Draft
from getajob.core.profile.schema import Basics, Experience, Profile, Project

HERE = Path(__file__).parent
SIZES = (10.5, 10, 9.5)  # points; below that a page is hard to read
_ODD = re.compile("[\ufffd\u200b-\u200f\ufb00-\ufb06\ue000-\uf8ff]")
_SITES = {
    "github.com": "GitHub", "gitlab.com": "GitLab", "linkedin.com": "LinkedIn",
    "drive.google.com": "Google Drive",
}  # fmt: skip

# Standard names, because hiring software looks for them, and how people write them.
SECTIONS = {
    "education": ("Education", r"education|academic"),
    "skills": ("Skills", r"skills|competenc|technologies"),
    "experience": ("Work Experience", r"experience|employment|work history"),
    "projects": ("Projects", r"projects?|portfolio"),
    "achievements": ("Achievements", r"achievements?|awards?|honou?rs|certificat"),
}
DEFAULT_ORDER = ("experience", "projects", "skills", "education", "achievements")


@dataclass(frozen=True)
class Run:
    text: str
    bold: bool = False
    url: str | None = None


@dataclass
class Block:
    kind: str  # name, contact, h, row, p, li, para
    runs: list[Run]
    right: str = ""  # set against the right margin

    @property
    def text(self) -> str:
        return "".join(r.text for r in self.runs) + self.right


@dataclass
class Resume:
    blocks: list[Block]
    pages: int
    pdf: bytes
    size: float
    dropped: list[str] = field(default_factory=list)  # ids left out to fit


def section_order(resume_text: str) -> list[str]:
    """The order of the user's own resume; anything it lacks keeps its default place at the end."""
    found: dict[str, int] = {}
    for n, line in enumerate(resume_text.splitlines()):
        words = line.strip(" :-_*#|\t")
        if not words or len(words.split()) > 5 or words[-1] in ".,;" or ":" in words:
            continue
        for key, (_, pattern) in SECTIONS.items():
            if key not in found and re.search(rf"\b(?:{pattern})\b", words, re.I):
                found[key] = n
                break
    return sorted(found, key=found.__getitem__) + [k for k in DEFAULT_ORDER if k not in found]


def _joined(*parts: str | None, by: str = ", ") -> str:
    return by.join(p for p in parts if p)


def _short(link: str) -> str:
    return re.sub(r"^https?://(?:www\.)?", "", link).rstrip("/")


def _web(link: str) -> str | None:
    return link if urlsplit(link).scheme in ("http", "https") else None


def _label(link: str) -> str:
    """A known site by name, so that the contact line stays on one line."""
    return _SITES.get(urlsplit(link).netloc.removeprefix("www."), _short(link))


def _site(link: str) -> str:
    host = urlsplit(link).netloc.removeprefix("www.")
    return _SITES.get(host, host or link)


def _header(basics: Basics) -> list[Block]:
    parts = [Run(basics.email, url=f"mailto:{basics.email}")] if basics.email else []
    parts += [Run(x) for x in (basics.phone, basics.location) if x]
    parts += [Run(_label(x), url=_web(x)) for x in basics.links]
    runs = [r for part in parts for r in (Run(" | "), part)][1:]
    return [Block("name", [Run(basics.name)]), *([Block("contact", runs)] if runs else [])]


def shown_lines(
    entry: Experience | Project, draft: Draft, originals: set[str], skip: set[str]
) -> list[tuple[str, str]]:
    """(id, text) of the lines to print. ``originals`` keep the user's own wording."""
    own = {b.id: b.text for b in entry.bullets}
    chosen = next((e for e in (*draft.experience, *draft.projects) if e.id == entry.id), None)
    if chosen is None or not chosen.lines:
        lines = list(own.items())
    else:
        lines = [
            (x.id, x.text if x.text and x.id not in originals else own[x.id]) for x in chosen.lines
        ]
    return [x for x in lines if x[0] not in skip]


def resume_blocks(
    draft: Draft,
    profile: Profile,
    originals: set[str] = frozenset(),
    order: list[str] | None = None,
    skip: set[str] = frozenset(),
) -> list[Block]:
    def lines(entry: Experience | Project) -> list[Block]:
        return [Block("li", [Run(t)]) for _, t in shown_lines(entry, draft, originals, skip)]

    parts: dict[str, list[Block]] = {k: [] for k in SECTIONS}
    skills, groups = {s.id: s for s in profile.skills}, {}
    for skill in (skills[i] for i in draft.skills):
        groups.setdefault(skill.category or "", []).append(skill.name)
    for name, members in groups.items():
        label = [Run(f"{name}: ", True)] if name else []
        parts["skills"].append(Block("p", [*label, Run(", ".join(members))]))

    for job in profile.experience:  # all of them, in the user's order: no hidden gaps
        where = _joined(job.company, job.location)
        title = [Run(job.title, True), Run(f", {where}")]
        parts["experience"] += [
            Block("row", title, _joined(job.start, job.end, by=" - ")),
            *lines(job),
        ]

    owned = {p.id: p for p in profile.projects}
    for project in (owned[e.id] for e in draft.projects if e.id not in skip):
        title = [Run(project.name, True)]
        for link in project.links[:2]:
            title += [Run(" | "), Run(_site(link), url=_web(link))]
        body = lines(project) or ([Block("li", [Run(project.summary)])] if project.summary else [])
        if project.tech:
            tech = [Run("Technologies: ", True), Run(", ".join(project.tech))]
            body.append(Block("li", tech))
        parts["projects"] += [Block("row", title, project.date or ""), *body]

    for e in profile.education:
        title = [Run(e.institution, True)] + ([Run(f", {e.location}")] if e.location else [])
        parts["education"].append(Block("row", title, _joined(e.start, e.end, by=" - ")))
        if detail := _joined(e.degree, e.score, by=" | "):
            parts["education"].append(Block("p", [Run(detail)]))

    for a in profile.achievements:
        parts["achievements"].append(Block("li", [Run(_joined(a.text, a.date, by=" | "))]))

    blocks = _header(profile.basics)
    for key in order or DEFAULT_ORDER:
        if parts[key]:
            blocks += [Block("h", [Run(SECTIONS[key][0])]), *parts[key]]
    return blocks


def letter_text(draft: Draft, profile: Profile, company: str) -> str:
    body = "\n\n".join(c.text for c in draft.letter)
    return f"Dear hiring team at {company},\n\n{body}\n\nRegards,\n{profile.basics.name}"


def letter_blocks(text: str, profile: Profile) -> list[Block]:
    parts = (p.strip() for p in text.replace("\r\n", "\n").split("\n\n"))
    return _header(profile.basics) + [Block("para", [Run(p)]) for p in parts if p]


def make_pdf(blocks: list[Block], size: float, title: str, author: str) -> tuple[bytes, int]:
    out: list[dict] = []
    for block in blocks:
        item = asdict(block)
        if block.kind != "li":
            out.append(item)
        elif out and out[-1]["kind"] == "list":
            out[-1]["items"].append(item)
        else:
            out.append({"kind": "list", "items": [item]})
    data = {"blocks": out, "size": size, "title": title, "author": author}
    pdf = typst.compile(
        str(HERE / "page.typ"),
        sys_inputs={"data": json.dumps(data)},
        font_paths=[str(HERE / "fonts")],
        ignore_system_fonts=True,  # the same page on every computer
    )
    with pymupdf.open("pdf", pdf) as doc:
        return pdf, len(doc)


def _least_relevant(draft: Draft, profile: Profile) -> list[str]:
    """What to leave out first. Every job and the first two projects always stay."""
    out: list[str] = []
    owned = {p.id: p for p in profile.projects}

    def ids(entry: Experience | Project) -> list[str]:
        return [i for i, _ in shown_lines(entry, draft, set(), set())]

    projects = [owned[e.id] for e in draft.projects]
    for keep in (2, 1):
        for project in reversed(projects):
            out += [i for i in reversed(ids(project)[keep:]) if i not in out]
    out += [p.id for p in reversed(projects[2:])]
    for job in reversed(profile.experience):
        out += reversed(ids(job)[2:])
    return out


def fit_resume(
    draft: Draft, profile: Profile, originals: set[str], order: list[str], max_pages: int
) -> Resume:
    """The largest readable size that fits; if none does, leave out the least relevant lines."""

    def attempt(size: float, skip: list[str]) -> Resume:
        blocks = resume_blocks(draft, profile, originals, order, set(skip))
        name = profile.basics.name
        pdf, pages = make_pdf(blocks, size, f"{name} - Resume", name)
        return Resume(blocks, pages, pdf, size, skip)

    for size in SIZES:
        if (made := attempt(size, [])).pages <= max_pages:
            return made
    spare = _least_relevant(draft, profile)
    low, high, best = 1, len(spare), None
    while low <= high:
        middle = (low + high) // 2
        made = attempt(SIZES[-1], spare[:middle])
        if made.pages <= max_pages:
            best, high = made, middle - 1
        else:
            low = middle + 1
    return best or attempt(SIZES[-1], [])  # nothing helps: show everything on more pages


def _hyperlink(paragraph, run: Run) -> None:
    target = paragraph.part.relate_to(run.url, RELATIONSHIP_TYPE.HYPERLINK, is_external=True)
    link = OxmlElement("w:hyperlink")
    link.set(qn("r:id"), target)
    piece = paragraph.add_run(run.text)
    piece.bold, piece.underline, piece.font.color.rgb = run.bold, True, RGBColor(0x1A, 0x4F, 0xA3)
    link.append(piece._r)
    paragraph._p.append(link)


def _rule_below(paragraph) -> None:
    border, bottom = OxmlElement("w:pBdr"), OxmlElement("w:bottom")
    for name, value in (("val", "single"), ("sz", "4"), ("space", "1"), ("color", "6E6E6E")):
        bottom.set(qn(f"w:{name}"), value)
    border.append(bottom)
    paragraph._p.get_or_add_pPr().insert_element_before(
        border, "w:shd", "w:tabs", "w:suppressAutoHyphens", "w:spacing", "w:ind", "w:jc", "w:rPr"
    )


_WORD_STYLES = {"name": "Title", "h": "Heading 1", "li": "List Bullet"}
_SPACING = {"h": (8, 3), "row": (4, 1), "para": (0, 9), "name": (0, 2)}  # before, after


def write_docx(path: Path, blocks: list[Block], size: float, title: str, author: str) -> None:
    doc = Document()
    doc.core_properties.title, doc.core_properties.author = title, author
    section = doc.sections[0]
    section.page_width, section.page_height = Pt(595.3), Pt(841.9)
    section.left_margin = section.right_margin = Pt(42.5)
    section.top_margin = section.bottom_margin = Pt(34)
    width = section.page_width - section.left_margin - section.right_margin
    scale = {"Normal": 1, "List Bullet": 1, "Heading 1": 1, "Title": 1.45}
    for name, factor in scale.items():
        style = doc.styles[name]
        fonts = style.element.get_or_add_rPr().get_or_add_rFonts()
        for key in list(fonts.attrib):  # the theme's font would win otherwise
            del fonts.attrib[key]
        for key in ("ascii", "hAnsi", "cs", "eastAsia"):
            fonts.set(qn(f"w:{key}"), "Cambria")
        style.font.size = Pt(round(size * factor * 2) / 2)
        if factor != 1 or name == "Heading 1":
            style.font.bold, style.font.color.rgb = True, RGBColor(0, 0, 0)
    for old in doc.styles["Title"].element.iter(qn("w:pBdr")):
        old.getparent().remove(old)
        break
    for block in blocks:
        paragraph = doc.add_paragraph(style=_WORD_STYLES.get(block.kind))
        layout = paragraph.paragraph_format
        before, after = _SPACING.get(block.kind, (0, 1))
        layout.space_before, layout.space_after, layout.line_spacing = Pt(before), Pt(after), 1.0
        if block.kind in ("name", "contact"):
            paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
        for run in block.runs:
            if run.url:
                _hyperlink(paragraph, run)
            else:
                piece = paragraph.add_run(run.text)
                piece.bold = run.bold or None
                piece.font.all_caps = True if block.kind == "h" else None
        if block.kind == "h":
            _rule_below(paragraph)
        if block.right:
            layout.tab_stops.add_tab_stop(width, WD_TAB_ALIGNMENT.RIGHT)
            paragraph.add_run(f"\t{block.right}").bold = True
        layout.keep_with_next = True if block.kind in ("h", "row") else None
    doc.save(path)


def _read_pdf(pdf: Path) -> tuple[str, set[str], int]:
    with pymupdf.open(pdf) as doc:
        links = {link.get("uri") for page in doc for link in page.get_links()}
        return "\n".join(page.get_text() for page in doc), links, len(doc)


def _read_docx(path: Path) -> tuple[str, set[str], int]:
    doc = Document(path)
    links = {r.target_ref for r in doc.part.rels.values() if r.reltype.endswith("/hyperlink")}
    return "\n".join(p.text for p in doc.paragraphs), links, 0


def problems(path: Path, blocks: list[Block]) -> list[str]:
    """Read a finished file the way hiring software does. An empty list means all is well."""
    read: Callable = _read_pdf if path.suffix == ".pdf" else _read_docx
    text, links, _ = read(path)
    found = [f"odd character {c!r}" for c in sorted(set(_ODD.findall(text)))]

    def squeezed(value: str) -> str:
        return "".join(value.split()).casefold()

    text, position = squeezed(text), 0
    for block in blocks:
        for part in filter(None, ("".join(r.text for r in block.runs), block.right)):
            at = text.find(squeezed(part), position)
            if at < 0:
                found.append(f"missing or out of order: {part[:60]!r}")
            else:
                position = at + len(squeezed(part))
    wanted = {r.url for b in blocks for r in b.runs if r.url}
    known = {x.rstrip("/") for x in links if x}
    found += [f"link is missing: {x}" for x in sorted(wanted) if x.rstrip("/") not in known]
    return [f"{path.name}: {x}" for x in found]


def page_image(pdf: Path, number: int) -> bytes | None:
    with pymupdf.open(pdf) as doc:
        if not 1 <= number <= len(doc):
            return None
        return doc[number - 1].get_pixmap(dpi=110).tobytes("png")
