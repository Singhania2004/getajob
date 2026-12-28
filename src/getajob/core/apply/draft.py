"""What Claude drafts for one application, and the checks that keep it truthful.

- Resume lines are picked by id. A rewrite may only reuse words of the same entry, and numbers of
  the same line, so it can shorten and reorder but not add.
- A rewrite may also borrow the advert's words for a need that cites that line. It is then only a
  suggestion: the user's own wording is printed until they tick it.
- In the letter, message and interview notes, whatever is said about the user must cite profile
  items, and names, numbers and claims of seniority must come from those items.

Words can still be recombined misleadingly, which is why the page shows the user every change.
"""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, Field

from getajob.core.jobs.models import Job
from getajob.core.match.review import job_facts, plain_text
from getajob.core.profile.grounding import contains_term, normalize, unsupported_tokens
from getajob.core.profile.schema import Experience, Item, Profile, Project

_WORD = re.compile(r"[^\W_][\w+#./-]*")
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
# Joining words, and plain verbs that claim no more than the entry itself does.
_NEUTRAL = set(
    """
    a an and as at both but by each for from in into is it its of on or over per so than
    that the their them then these this those to through under up via was were when where
    which while with within without are be been also add build built create develop design
    implement make made use work write wrote include support enable
    """.split()  # noqa: SIM905
)
_BIG_CLAIMS = set(
    """
    led lead leading managed owned headed directed architected spearheaded expert expertise
    senior extensive proven mastery advanced professional professionally fluent years decade
    award-winning certified specialist
    """.split()  # noqa: SIM905
)
_COMMON = set(
    """
    ability and another any basic command degree engineering front end field framework
    frameworks good knowledge language languages line more not one other processes
    production projects required software stated systems team tools understanding user web
    year
    """.split()  # noqa: SIM905
)
_ABOUT_ME = re.compile(r"\b(?:I|I'm|I've|I'd|my|me)\b")
_CLAIMING = re.compile(
    r"\b(?:have|had|built|made|worked|work|know|used|use|studied|did|wrote|ran|experience\w*|"
    r"skill\w*|proficient|familiar|strong|background|expert\w*|qualified|trained|led|managed)\b",
    re.I,
)
_HEADING = re.compile(
    r"^\W*(?:\w+\W+){0,4}(?:about|benefits|company|description|gain|location|offer|overview|"
    r"preferred|qualifications?|requirements?|responsibilities|role|skills|we|you|you'll)"
    r"(?:\W+\w+){0,3}\W*$",
    re.I | re.M,
)
_PLACEHOLDER = re.compile(r"\[[^\]]*\]|\{[^}]*\}|<[^>]*>|\bX{2,}\b")


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Line(_Model):
    id: str = Field(description="Id of a bullet of this entry.")
    text: str | None = Field(
        default=None, max_length=400, min_length=1,
        description="Only to reword it, with words already in the entry, or with the wording of a "
        "need that cites this line. Omit to keep it as is.",
    )  # fmt: skip


class Entry(_Model):
    id: str = Field(description="Id of an experience or project.")
    lines: list[Line] = Field(default_factory=list, description="Most relevant first.")


class Claim(_Model):
    text: str = Field(min_length=1, max_length=600, description="One to three plain sentences.")
    profile_ids: list[str] = Field(
        default_factory=list, description="Required if it says anything about the user."
    )
    job_quote: str | None = Field(
        default=None, description="Verbatim from the advert, if it refers to something there."
    )


class Prep(_Model):
    question: str = Field(min_length=1, max_length=250)
    job_quote: str = Field(description="Verbatim from the advert: why they may ask this.")
    answer_from: Claim = Field(description="What to draw on. An honest gap is a fine answer.")


class Need(_Model):
    """Something the advert asks for, and where the user shows it."""

    need: str = Field(min_length=1, max_length=120, description="In the advert's own terms.")
    job_quote: str = Field(min_length=1, description="Verbatim from the advert.")
    profile_ids: list[str] = Field(
        default_factory=list, description="Items that truly show it. Empty if none does."
    )
    question: str | None = Field(
        default=None, max_length=200,
        description="If nothing shows it: a plain question that finds out whether the user has it.",
    )  # fmt: skip


class Draft(_Model):
    job_id: int
    needs: list[Need] = Field(
        default_factory=list, max_length=12, description="The main requirements, first ones first."
    )
    skills: list[str] = Field(min_length=1, description="Skill ids to list, most relevant first.")
    experience: list[Entry] = Field(
        default_factory=list, description="Only to reorder or reword. Every job stays listed."
    )
    projects: list[Entry] = Field(
        default_factory=list, max_length=6, description="The most relevant ones, best first."
    )
    letter: list[Claim] = Field(
        min_length=2, max_length=6,
        description="Paragraphs, without greeting or sign-off: the server adds those.",
    )  # fmt: skip
    message: list[Claim] = Field(
        min_length=1, max_length=3, description="Short note asking someone there for a referral."
    )
    prep: list[Prep] = Field(default_factory=list, max_length=6)


def _own_text(item: Item) -> str:
    data = item.model_dump(exclude={"id", "evidence", "conflicts", "bullets"})
    values = [x for v in data.values() if v for x in (v if isinstance(v, list) else [v])]
    return " \n ".join(normalize(str(x)) for x in values)


def _entry_text(entry: Experience | Project) -> str:
    return " \n ".join([_own_text(entry), *(_own_text(b) for b in entry.bullets)])


def _stem(word: str) -> str:
    if len(word) <= 4:
        return word
    word = re.sub(r"(?:ing|ed|es|s|e)$", "", word)
    return word[:-1] if len(word) > 3 and word[-1] == word[-2] else word


def _words(text: str) -> list[str]:
    return [
        part
        for w in _WORD.findall(normalize(text))
        for part in re.split(r"[-/]", w.rstrip(".-/"))
        if part
    ]


_NEUTRAL_STEMS = {_stem(w) for w in _NEUTRAL}


def _numbers(text: str) -> set[str]:
    return {n.replace(",", "") for n in _NUMBER.findall(normalize(text))}


def lacked(need: str, profile: Profile) -> bool:
    """The user already said they do not have it, so it is not asked again."""
    asked = normalize(need)
    return any(normalize(x) in asked or asked in normalize(x) for x in profile.lacks)


def _new_words(line: Line, source: Experience | Project) -> list[str]:
    allowed = {_stem(w) for w in _words(_entry_text(source))} | _NEUTRAL_STEMS
    return [w for w in _words(line.text or "") if _stem(w) not in allowed]


def borrowed_lines(draft: Draft, profile: Profile) -> set[str]:
    """Lines reworded with the advert's terms, which only the user can confirm."""
    owned = {e.id: e for e in (*profile.experience, *profile.projects)}
    return {
        line.id
        for entry in (*draft.experience, *draft.projects)
        for line in entry.lines
        if entry.id in owned and _new_words(line, owned[entry.id])
    }


def _check_entries(
    chosen: list[Entry], owned: list, kind: str, needs: list[Need], banned: set[str]
) -> list[str]:
    errors = []
    by_id = {e.id: e for e in owned}
    if len({e.id for e in chosen}) < len(chosen):
        errors.append(f"{kind}: an entry is listed twice.")
    for entry in chosen:
        source = by_id.get(entry.id)
        if source is None:
            errors.append(f"{kind}: unknown id {entry.id!r}.")
            continue
        bullets = {b.id: b.text for b in source.bullets}
        if len({x.id for x in entry.lines}) < len(entry.lines):
            errors.append(f"{entry.id}: a line is listed twice.")
        for line in entry.lines:
            if line.id not in bullets:
                errors.append(f"{entry.id}: {line.id!r} is not one of its bullets.")
            elif line.text:
                lent = {
                    _stem(w)
                    for n in needs
                    if line.id in n.profile_ids
                    for w in _words(f"{n.need} {n.job_quote}")
                    if w not in banned and w not in _BIG_CLAIMS
                }
                new = [w for w in _new_words(line, source) if _stem(w) not in lent]
                if new:
                    errors.append(f"{line.id}: {new} not in the user's own words for this entry.")
                if extra := _numbers(line.text) - _numbers(bullets[line.id]):
                    errors.append(f"{line.id}: {sorted(extra)} not in the original line.")
    return errors


def _gap_words(gaps: list[str]) -> set[str]:
    """What a full review found missing, which must not turn up as a strength."""
    words = {
        w for gap in gaps for w in _words(gap) if len(w) > 2 and _stem(w) not in _NEUTRAL_STEMS
    }
    return {w for w in words if not _CLAIMING.fullmatch(w)} - _BIG_CLAIMS - _COMMON


def _advert_names(job: Job) -> set[str]:
    """Names the advert uses, such as tools, so that lower case cannot hide them."""
    text = _HEADING.sub("", plain_text(job.description or ""))
    plain = set(re.findall(r"(?<!\w)[a-z][\w+#.-]*", text))
    names = set()
    for match in re.finditer(r"(?<!\w)\w[\w+#.-]*", text):
        word = match[0].rstrip(".-")
        before = text[: match.start()].rstrip(" ")
        starts = not before or before[-1] in ".!?:;\n-•"
        if word != word.lower() and not (starts and word[1:] == word[1:].lower()):
            names.add(word.casefold())
    return names - plain


def check_draft(
    draft: Draft, job: Job, profile: Profile, gaps: list[str] | None = None
) -> list[str]:
    """Every problem found; an empty list means it may be shown to the user.

    ``gaps`` are the needs a full review found missing. The letter and message may not claim them;
    interview notes may, because that is where to be honest about them.
    """
    unmet = [n.need for n in draft.needs if not n.profile_ids]
    missing_skills = _gap_words([*(gaps or []), *unmet, *profile.lacks])
    posting = normalize(job_facts(job))
    names = _advert_names(job)
    support = {i.id: _own_text(i) for i in profile.items()}
    for parent in (*profile.experience, *profile.projects):
        support[parent.id] = _entry_text(parent)
        for bullet in parent.bullets:
            support[bullet.id] = f"{_own_text(bullet)} \n {_own_text(parent)}"
    employer = normalize(f"{job.company} \n {job.title}")
    errors: list[str] = []

    skills = {s.id for s in profile.skills}
    if unknown := [i for i in draft.skills if i not in skills]:
        errors.append(f"skills: unknown ids {unknown}.")
    if len(set(draft.skills)) < len(draft.skills):
        errors.append("skills: an id is listed twice.")
    everything = " \n ".join(support.values())
    banned = {w for w in names | missing_skills if not contains_term(w, everything)}
    for kind, chosen, owned in (
        ("experience", draft.experience, profile.experience),
        ("projects", draft.projects, profile.projects),
    ):
        errors += _check_entries(chosen, owned, kind, draft.needs, banned)

    def quoted(quote: str | None, where: str) -> None:
        if quote is not None and normalize(plain_text(quote)) not in posting:
            errors.append(f"{where}: quote is not in the advert: {quote!r}")

    def claim(c: Claim, where: str, banned: set[str]) -> None:
        quoted(c.job_quote, where)
        if found := _PLACEHOLDER.findall(c.text):
            errors.append(f"{where}: placeholder {found} left in the text.")
        if unknown := [i for i in c.profile_ids if i not in support]:
            errors.append(f"{where}: unknown profile ids {unknown}.")
            return
        if not c.profile_ids:
            if any(_ABOUT_ME.search(s) and _CLAIMING.search(s) for s in _sentences(c.text)):
                errors.append(f"{where}: says something about the user but cites no profile_ids.")
            if missing := unsupported_tokens(c.text, f"{posting} \n i"):
                errors.append(f"{where}: {missing} not in the advert.")
            return
        own = " \n ".join(support[i] for i in c.profile_ids)
        backing = f"{own} \n {employer}"
        missing = unsupported_tokens(c.text, f"{backing} \n i")
        words = set(_words(c.text)) | set(normalize(c.text).replace(",", " ").split())
        missing += [
            w for w in sorted(words & banned) if w not in map(str.casefold, missing)
            and not contains_term(w, backing)
        ]  # fmt: skip
        if missing:
            errors.append(
                f"{where}: {missing} not in the cited profile items. Cite the item that shows it, "
                "or put what the employer says in a separate paragraph without profile_ids."
            )
        if big := [w for w in sorted(words & _BIG_CLAIMS) if not contains_term(w, own)]:
            errors.append(f"{where}: {big} claims more than the cited items show.")

    for n, need in enumerate(draft.needs, 1):
        quoted(need.job_quote, f"need {n}")
        if unknown := [i for i in need.profile_ids if i not in support]:
            errors.append(f"need {n}: unknown profile ids {unknown}.")
        if missing := unsupported_tokens(need.need, posting):
            errors.append(f"need {n}: {missing} not in the advert.")
        if not (need.profile_ids or need.question or lacked(need.need, profile)):
            errors.append(f"need {n}: nothing shows it, so add a question for the user.")
    for n, c in enumerate(draft.letter, 1):
        claim(c, f"letter {n}", names | missing_skills)
    for n, c in enumerate(draft.message, 1):
        claim(c, f"message {n}", names | missing_skills)
    for n, p in enumerate(draft.prep, 1):
        quoted(p.job_quote, f"prep {n}")
        claim(p.answer_from, f"prep {n} answer", names)
    return errors


def _sentences(text: str) -> list[str]:
    return re.split(r"(?<=[.!?])\s+", text)
