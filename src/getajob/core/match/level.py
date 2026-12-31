"""Read the seniority a posting asks for, from its title and its wording."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Literal

from getajob.core.search.schema import JobSearch

LEVELS = ["student", "entry", "mid", "senior", "lead", "manager", "executive"]
# Years of experience a person at each level typically has (from, up to).
_YEARS = {
    "student": (0, 1), "entry": (0, 2), "mid": (2, 5), "senior": (5, 10),
    "lead": (7, 99), "manager": (5, 99), "executive": (10, 99),
}  # fmt: skip
_TITLE_LEVELS: list[tuple[str, str]] = [
    (r"intern|internship|trainee|working student|apprentice", "student"),
    (r"junior|jr|graduate|fresher|entry.level|new grad", "entry"),
    (r"vp|vice president|chief|cto|ceo|cfo|director|head", "executive"),
    (r"manager|supervisor", "manager"),
    (
        # "Staff" is a high level only in technical titles: a staff nurse is not a lead.
        r"lead(?! gen)|principal|architect"
        r"|staff (?=(?:[\w/&-]+ ){0,3}(?:engineer|scientist|developer|designer|researcher))",
        "lead",
    ),
    (r"senior|sr", "senior"),
]
# "Engineer III", but not "IV Therapy Nurse".
_GRADE = re.compile(r"(?<=\w )(II|III|IV)(?=\s*(?:$|[-–,(:/|]))")
_NUMBER = r"(\d{1,2})(?:\s*(?:\+|plus|or more))?(?:\s*(?:-|–|to)\s*(\d{1,2}))?\s*\+?\s*"
_YEAR = r"(?:years?|yrs?)\b"
# "3+ years of ... experience" or "Experience: 3-5 years", within one sentence.
_DEMANDS = [
    re.compile(_NUMBER + _YEAR + r"[^.\n;]{0,60}?\bexperience", re.I),
    re.compile(r"\bexperience\b[^.\n;\d]{0,40}?" + _NUMBER + _YEAR, re.I),
    # "5+ years in software engineering": the plus or range marks it as a requirement.
    re.compile(
        r"(\d{1,2})\s*(?:\+|plus|or more|(?:-|–|to)\s*(\d{1,2})\s*\+?)\s*"
        + _YEAR
        + r"\s+(?:in|as|of|with|building|working|developing|designing|managing|leading)\b",
        re.I,
    ),
]
_WORDS = [
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
]
# "four", "four (4)": read as a number only where years follow, as in "two to four years".
_IN_WORDS = re.compile(
    rf"\b({'|'.join(_WORDS)})\b(?:\s*\(\d{{1,2}}\))?"
    rf"(?=\s*(?:\+|plus|or more)?\s*(?:(?:-|–|to)\s*(?:\d{{1,2}}|{'|'.join(_WORDS)})\b"
    r"(?:\s*\(\d{1,2}\))?\s*\+?)?\s*(?:years?|yrs?)\b)",
    re.I,
)
_AT_MOST = re.compile(r"\b(?:up to|at most|maximum(?: of)?|less than|under)\s*$", re.I)
_ABOUT_COMPANY = re.compile(r"\b(we|our|us|company|firm|team has|founded|over the)\b", re.I)


@dataclass(frozen=True)
class Demand:
    minimum: int
    maximum: int | None
    quote: str


def _digits(text: str) -> str:
    return _IN_WORDS.sub(lambda m: str(_WORDS.index(m[1].lower()) + 1), text)


@lru_cache(maxsize=4096)
def years_wanted(experience: str | None, title: str, description: str | None) -> Demand | None:
    """The board's own field, else the title, else the strictest requirement in the text."""
    for text in (experience or "", title):
        if match := re.search(_NUMBER + _YEAR, _digits(text), re.I):
            return Demand(int(match[1]), int(match[2]) if match[2] else None, text.strip())
    demands = []
    body = _digits(re.sub(r"[*_\\]", "", description or ""))
    for pattern in _DEMANDS:
        for match in pattern.finditer(body):
            before = match.string[max(0, match.start() - 60) : match.start()]
            before = re.split(r"[.\n;]", before)[-1]
            if int(match[1]) <= 20 and not _ABOUT_COMPANY.search(before + match[0]):
                quote = " ".join(match[0].split())
                low, high = int(match[1]), int(match[2]) if match[2] else None
                if high is None and _AT_MOST.search(match.string[: match.start(1)]):
                    low, high = 0, low
                demands.append(Demand(low, high, quote))
    return max(demands, key=lambda d: d.minimum, default=None)


def title_level(title: str, roles: list[str]) -> str | None:
    """A word that is part of the wanted role itself ('Product Manager') is not a level."""
    for pattern, level in _TITLE_LEVELS:
        regex = re.compile(rf"\b(?:{pattern})(?<=\w)\b|\b(?:{pattern})(?<= )", re.I)
        if (match := regex.search(title)) and not (
            level not in ("student", "entry")
            and any(re.search(rf"\b{re.escape(match[0].strip())}\b", r, re.I) for r in roles)
        ):
            return level
    if grade := _GRADE.search(title):
        return "mid" if grade[1] == "II" else "senior"
    return None


@dataclass(frozen=True)
class LevelFit:
    status: Literal["ok", "stretch", "too_senior", "too_junior", "unknown"]
    note: str | None = None


def level_fit(
    search: JobSearch, title: str, experience: str | None, description: str | None
) -> LevelFit:
    wanted = search.seniority.values if search.seniority else []
    demand = years_wanted(experience, title, description)
    level = title_level(title, search.roles)
    asks = f"asks for {_span(demand)}" if demand else None
    if not wanted:
        return LevelFit("ok" if demand or level else "unknown", asks)
    ranks = [LEVELS.index(w) for w in wanted]
    ceiling = max(_YEARS[w][1] for w in wanted)
    floor = min(_YEARS[w][0] for w in wanted)
    # "Trainer cum Centre Lead, 0-1 years": stated years say more than a word in the title.
    beginner = demand and demand.maximum is not None and demand.maximum <= ceiling
    if level and not beginner and LEVELS.index(level) > max(max(ranks), LEVELS.index("mid")):
        return LevelFit("too_senior", asks or _role(level))
    if level and LEVELS.index(level) < min(ranks) and min(ranks) >= LEVELS.index("mid"):
        return LevelFit("too_junior", _role(level))
    if demand:
        if demand.minimum > ceiling + 1:
            return LevelFit("too_senior", asks)
        if demand.minimum > ceiling:
            return LevelFit("stretch", asks)
        if demand.maximum is not None and demand.maximum < floor:
            return LevelFit("too_junior", asks)
        return LevelFit("ok", asks)
    if level == "mid" and max(ranks) < LEVELS.index("mid"):
        return LevelFit("stretch", "title suggests a second-level role")
    return LevelFit("ok" if level else "unknown", _role(level) if level else None)


def _role(level: str) -> str:
    return "internship or trainee role" if level == "student" else f"{level} role"


def _span(demand: Demand) -> str:
    if demand.maximum and demand.maximum != demand.minimum:
        return f"{demand.minimum}-{demand.maximum} years"
    return "no prior experience" if demand.minimum == 0 else f"{demand.minimum}+ years"
