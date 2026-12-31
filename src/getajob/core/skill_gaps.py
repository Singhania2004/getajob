"""What the adverts for the user's kind of work keep asking for, and the profile does not show.

The AI only groups the wording and suggests a first step. Every number shown is counted here, from
the adverts stored now, and a gap that the adverts do not ask for is refused.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from getajob.config import Settings
from getajob.core import shortlist
from getajob.core.files import read_yaml, write_yaml
from getajob.core.jobs.store import dedupe_key
from getajob.core.match.fit import plausible_title, profile_skills
from getajob.core.match.level import years_wanted
from getajob.core.match.review import plain_text
from getajob.core.profile.grounding import normalize
from getajob.core.profile.schema import Profile
from getajob.core.shortlist import Entry

ENOUGH_ADVERTS = 10
MIN_ADVERTS = 2  # one employer's wish is not a pattern
MAX_TERMS = 120
_NAME = re.compile(r"(?<![\w.])(?:[A-Z][\w+#/-]*|[a-z]+[A-Z]\w*)(?: [A-Z][\w+#/-]*){0,2}")
_HEADER = "# Skills to learn, made on the page. Safe to delete; make it again there."


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Gap(_Model):
    name: str = Field(min_length=1, max_length=60, description="The skill, e.g. 'First aid'.")
    terms: list[str] = Field(
        min_length=1, max_length=8,
        description="How adverts write it, each spelled as they do. They are used to count.",
    )  # fmt: skip
    have: Literal["none", "some"] = Field(
        description="'some' if a profile item shows a part of it or something close."
    )
    profile_ids: list[str] = Field(default_factory=list, description="Required for 'some'.")
    step: str = Field(min_length=1, max_length=300, description="One small, concrete first step.")


class SkillGaps(_Model):
    gaps: list[Gap] = Field(min_length=1, max_length=8)


@dataclass
class Advert:
    entry: Entry
    text: str
    near: bool  # near the user's level

    def mentions(self, terms: list[str]) -> bool:
        return any(_found(t, self.text) for t in terms)


def _found(term: str, text: str) -> bool:
    """A name must match its capitals: "Excel" is not "excel in this role"."""
    flags = 0 if term != term.lower() else re.I
    return re.search(rf"(?<![\w+#]){re.escape(term)}(?![\w#]|\+\+)", text, flags) is not None


def adverts(entries: list[Entry]) -> list[Advert]:
    """Each advert for the user's kind of work once, wherever and at whatever level it is."""
    found, seen = [], set()
    for entry in entries:
        job = entry.job
        if not job.description or not plausible_title(job.title, entry.search.roles):
            continue
        # The same job from two sites, or under two spellings of the employer's name.
        same = {dedupe_key(job.company, job.title), normalize(job.description)}
        if not same & seen:
            near = entry.fit.level.status not in ("too_senior", "too_junior")
            text = f"{job.title}\n{plain_text(job.description)}"
            found.append(Advert(entry, text, near))
        seen |= same
    return found


def _known(profile: Profile) -> set[str]:
    return {s.casefold() for s in profile_skills(profile)}


def common_terms(found: list[Advert], profile: Profile) -> list[tuple[str, int]]:
    """Names many adverts mention and the profile does not, with the number of adverts."""
    counts: Counter[str] = Counter()
    for advert in found:
        names: set[str] = set()
        for match in _NAME.finditer(advert.text):
            words = match[0].rstrip("/-").split()
            # The first word of a line has a capital anyway, unless it is written like "AWS".
            before = advert.text[: match.start()].rstrip(" -•·")
            if (not before or before[-1] in "\n.:;!?") and words[0][1:] == words[0][1:].lower():
                words = words[1:]
            names |= {" ".join(words), *words}
        counts.update(n for n in names if len(n) > 1)
    known, plain = _known(profile), Counter[str]()
    for advert in found:
        plain.update(set(re.findall(r"\b[a-z]+\b", advert.text)))
    # "Experience" is an ordinary word that some adverts write with a capital.
    kept = [
        (n, c)
        for n, c in counts.most_common()
        if c >= MIN_ADVERTS and n.casefold() not in known and plain[n.casefold()] < c / 2
    ]
    return kept[:MAX_TERMS]


def _load(settings: Settings) -> tuple[list[Advert], Profile | None]:
    with shortlist.open_session(settings) as session:
        entries, profile = shortlist.load_entries(settings, session)
        return adverts(entries), profile


def context(settings: Settings) -> dict[str, Any]:
    """What the AI needs to name the gaps, or an ``error`` to show the user."""
    found, profile = _load(settings)
    if profile is None:
        return {"error": "Build your profile first."}
    if len(found) < ENOUGH_ADVERTS:
        return {
            "error": f"Only {len(found)} adverts for your kind of work are stored. "
            f"Find more jobs first; {ENOUGH_ADVERTS} are needed."
        }
    noted = [g for a in found if a.entry.review for g in a.entry.review.gaps]
    noted += [u.need for a in found if a.entry.read for u in a.entry.read.unmet]
    return {
        "adverts": len(found),
        "names_in_adverts": [f"{n}: {c}" for n, c in common_terms(found, profile)],
        "gaps_noted_in_reviews": list(dict.fromkeys(noted))[:60],
        "profile": shortlist.profile_brief(profile),
    }


def check(answer: SkillGaps, found: list[Advert], profile: Profile) -> list[str]:
    errors, used = [], set()
    known, ids = _known(profile), {i.id for i in profile.items()}
    for gap in answer.gaps:
        have = [t for t in [gap.name, *gap.terms] if t.casefold() in known]
        if have:
            errors.append(f"{gap.name}: the profile already lists {have}.")
        if absent := [t for t in gap.terms if not any(a.mentions([t]) for a in found)]:
            errors.append(f"{gap.name}: no advert contains {absent}. Remove or respell them.")
        elif sum(a.mentions(gap.terms) for a in found) < MIN_ADVERTS:
            errors.append(f"{gap.name}: fewer than {MIN_ADVERTS} adverts ask for it. Leave it out.")
        terms = {t.casefold() for t in gap.terms}
        if twice := terms & used:
            errors.append(f"{gap.name}: {sorted(twice)} already belong to another gap.")
        used |= terms
        if unknown := [i for i in gap.profile_ids if i not in ids]:
            errors.append(f"{gap.name}: unknown profile ids {unknown}.")
        if gap.have == "some" and not gap.profile_ids:
            errors.append(f"{gap.name}: 'some' needs the profile_ids that show it.")
    return errors


def save(settings: Settings, answer: SkillGaps) -> dict[str, Any]:
    found, profile = _load(settings)
    if profile is None:
        return {"saved": False, "errors": ["There is no profile yet."]}
    if errors := check(answer, found, profile):
        return {"saved": False, "errors": errors}
    data = {"made": date.today().isoformat(), **answer.model_dump(mode="json")}
    write_yaml(settings.skill_gaps_path, _HEADER, data)
    return {"saved": True, "errors": []}


def _saved(settings: Settings) -> tuple[str, list[Gap]]:
    try:
        data = read_yaml(settings.skill_gaps_path)
        return str(data["made"]), SkillGaps.model_validate({"gaps": data["gaps"]}).gaps
    except (OSError, UnicodeDecodeError, yaml.YAMLError, KeyError, TypeError, ValidationError):
        return "", []


def view(settings: Settings) -> dict[str, Any]:
    """The gaps, most wanted first, counted afresh. One the profile now covers is left out."""
    made, gaps = _saved(settings)
    found, profile = _load(settings)
    near = [a for a in found if a.near]
    known = _known(profile) if profile else set()
    names = {i.id: getattr(i, "name", None) or getattr(i, "title", None) for i in
             (profile.items() if profile else [])}  # fmt: skip
    rows = []
    for gap in gaps:
        if known & {t.casefold() for t in [gap.name, *gap.terms]}:
            continue
        asking = [a for a in found if a.mentions(gap.terms)]
        open_to = [a.entry for a in asking if a.entry.in_play and a.entry.result]
        open_to = sorted(open_to, key=lambda e: e.result["score"], reverse=True)
        rows.append(
            {
                "gap": gap,
                "near": sum(a.near for a in asking),
                "all": len(asking),
                "jobs": [e.job for e in open_to if e.for_today][:3],
                "shown_by": list(dict.fromkeys(n for i in gap.profile_ids if (n := names.get(i)))),
            }
        )
    rows.sort(key=lambda r: (r["near"], r["all"]), reverse=True)
    demands = [
        d
        for a in found
        if (d := years_wanted(a.entry.job.experience, a.entry.job.title, a.entry.job.description))
    ]
    return {
        "made": made,
        "rows": [r for r in rows if r["all"]],
        "adverts": len(found),
        "near": len(near),
        "years": {"stated": len(demands), "low": sum(d.minimum <= 1 for d in demands)},
        "enough": len(found) >= ENOUGH_ADVERTS,
        "has_profile": profile is not None,
    }
