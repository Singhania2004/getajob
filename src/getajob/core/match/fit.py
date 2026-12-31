"""Check one job against one search and the profile, without an LLM.

``blockers`` come only from what the user stated as a rule. ``ruled_out`` are clear mismatches of
place, level or field: the job is not read further, but can still be found with its reason.
``against`` are smaller doubts and ``unknown`` lists what the posting does not say; neither rules a
job out. A different title alone never does either, because titles vary too much.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache
from typing import Any

from getajob.core.jobs.models import Job
from getajob.core.jobs.store import dedupe_key, tokens
from getajob.core.match.level import LevelFit, level_fit, title_level
from getajob.core.match.mode import work_mode
from getajob.core.match.places import LocationFit, covered_by, is_remote, location_fit
from getajob.core.profile.schema import Profile
from getajob.core.search.schema import JobSearch

_PER_YEAR = {"hour": 2080, "day": 260, "week": 52, "month": 12, "year": 1}
_WEIGHTS = {"title": 35, "skills": 25, "similarity": 15, "location": 15, "freshness": 10}
# Used when the posting does not say: missing facts must not lift a job above a well-described one.
_UNSAID = {"skills": 0.35, "similarity": 0.4, "freshness": 0.4}
OLD_AFTER_DAYS = 45
ENOUGH_SKILLS = 3  # an advert naming this many of the user's skills is never "different work"


@dataclass
class Fit:
    score: float
    title: float
    location: LocationFit
    level: LevelFit
    skills: list[str] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    ruled_out: list[str] = field(default_factory=list)
    against: list[str] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)

    @property
    def eligible(self) -> bool:
        return not self.blockers and not self.ruled_out

    @property
    def objections(self) -> list[str]:
        return [*self.blockers, *self.ruled_out, *self.against]


def wishes(fit: Fit) -> tuple[str, str]:
    """Rate place, pay and job type by rule, so an edited search never needs a new review."""
    if fit.objections:
        return "weak", f"Against your wishes: {'; '.join(fit.objections)}."
    open_points = [u for u in fit.unknown if u.startswith("pay") or "location" in u]
    if open_points:
        return "unknown", f"Not settled: {'; '.join(open_points)}."
    return "strong", "Nothing about the place, pay or job type goes against what you asked for."


# Words for a level, not for a kind of work: sharing only these is no match.
LEVEL_WORDS = frozenset(
    [
        "intern",
        "interns",
        "internship",
        "trainee",
        "apprentice",
        "apprenticeship",
        "graduate",
        "fresher",
        "entry",
        "level",
        "junior",
        "jr",
        "mid",
        "senior",
        "sr",
    ]
)


def title_match(title: str, roles: list[str]) -> float:
    """Best share of a role's words found in the title (0 to 1)."""
    words, best = set(tokens(title)), 0.0
    for role in roles:
        wanted = set(tokens(role))
        shared = words & wanted
        if shared - LEVEL_WORDS or (shared and wanted <= LEVEL_WORDS):
            best = max(best, len(shared) / len(wanted))
    return best


# Job words used in every field: sharing only these says nothing about the work.
_ANY_FIELD = frozenset([
    "engineer", "engineering", "developer", "scientist", "analyst", "manager", "specialist",
    "consultant", "associate", "officer", "assistant", "coordinator", "executive", "director",
    "lead", "technician", "administrator", "expert", "representative", "professional",
    "and", "of", "the",
])  # fmt: skip


def _same_field(title: str, roles: list[str]) -> bool:
    """ "Hardware Engineer" is not a kind of "AI Engineer", but a charge nurse is a nurse."""
    words = set(tokens(title)) - LEVEL_WORDS
    for role in roles:
        wanted = [w for w in tokens(role) if w not in LEVEL_WORDS]
        if words & (set(wanted) - _ANY_FIELD or set(wanted)):
            return True
    return False


_INTERN = re.compile(r"\bintern(?:s|ship|ships)?\b", re.I)


def is_internship(title: str) -> bool:
    return bool(_INTERN.search(title))


def for_job(search: JobSearch, title: str, types: list[str]) -> JobSearch:
    """The search with the places that hold for this job. Boards often file interns as full-time."""
    return search.for_types(["internship"] if is_internship(title) else types)


@lru_cache(maxsize=64)
def _subjects(roles: tuple[str, ...]) -> frozenset[str]:
    """What an advert for this work would mention: "AI", "machine learning", "data scientist"."""
    names = [[w for w in tokens(r) if w not in LEVEL_WORDS] for r in roles]
    fields = [[w for w in name if w not in _ANY_FIELD] for name in names]
    phrases = {w for f in fields if len(f) > 1 for w in f}
    found = set()
    for role, name, words in zip(roles, names, fields, strict=True):
        # "Data" alone says nothing if the user also wrote "data science", but "AI" does.
        vague = len(words) == 1 and len(words[0]) > 3 and words[0] in phrases
        found.add(" ".join(name if vague or not words else words))
        if words and words == tokens(role):
            found.add(words[-1])  # a "staff nurse" is a nurse
    return frozenset(found)


@lru_cache(maxsize=4096)
def _mentions(roles: tuple[str, ...], description: str) -> bool:
    text = f" {' '.join(tokens(description))} "
    # A role that is only a level, such as "Intern", accepts any kind of work.
    return any(not s or f" {s} " in text or f" {s}s " in text for s in _subjects(roles))


def related(title: str, description: str, roles: list[str]) -> bool:
    return _same_field(title, roles) or _mentions(tuple(roles), description)


def plausible_title(title: str, roles: list[str]) -> bool:
    return title_match(title, roles) >= 0.5 and _same_field(title, roles)


def plausible(
    title: str,
    locations: list[str],
    work_mode: str | None,
    searches: list[JobSearch],
    types: list[str] | None = None,
) -> bool:
    """Worth storing at all? Used for company boards, which list every job they have."""
    return any(
        plausible_title(title, s.roles)
        and location_fit(locations, work_mode, for_job(s, title, types or [])).status != "elsewhere"
        for s in searches
    )


def profile_skills(profile: Profile | None) -> list[str]:
    if profile is None:
        return []
    names = [s.name for s in profile.skills] + [t for p in profile.projects for t in p.tech]
    return list({n.casefold(): n for n in reversed(names)}.values())[::-1]


def matched_skills(names: list[str], text: str) -> list[str]:
    return list(_matched(tuple(names), text))


@lru_cache(maxsize=4096)  # every page load asks this about every stored job
def _matched(names: tuple[str, ...], text: str) -> tuple[str, ...]:
    found, folded = [], text.casefold()
    for name in names:
        if name.casefold() not in folded:
            continue
        # Very short names ("C", "Go", "R") collide with ordinary words unless the case matches.
        flags = 0 if len(name) <= 2 else re.I
        if re.search(rf"(?<![\w+#-]){re.escape(name)}(?![\w+#-])", text, flags):
            found.append(name)
    return tuple(found)


def yearly_pay(job: Job) -> tuple[float, str] | None:
    """The most the posting offers, per year."""
    amount = job.salary_max or job.salary_min
    if not (amount and job.salary_currency and job.salary_period):
        return None
    return amount * _PER_YEAR[job.salary_period], job.salary_currency


def employment(job: Job) -> list[str]:
    kinds = list(job.employment_types)
    if title_level(job.title, []) == "student" and "internship" not in kinds:
        kinds.append("internship")
    return kinds


def _check_choice(fit: Fit, choice: Any, have: list[str], label: str) -> None:
    if not (choice and choice.values):
        return
    wanted = {str(v).casefold() for v in choice.values}
    if not have:
        fit.unknown.append(f"{label} not stated")
    elif not wanted & {h.casefold() for h in have}:
        reason = f"{label}: {', '.join(have).replace('_', ' ')}"
        (fit.blockers if choice.strength == "must" else fit.against).append(reason)


def _check_pay(fit: Fit, job: Job, search: JobSearch) -> None:
    rule = search.salary
    if not (rule and rule.minimum):
        return
    if covered_by(rule.except_locations, job.locations):
        return
    if "remote" in rule.except_work_modes and is_remote(job.locations, work_mode(job)):
        return
    if work_mode(job) in rule.except_work_modes or set(employment(job)) & set(rule.except_types):
        return
    floor = rule.minimum * _PER_YEAR[rule.period]
    offer = yearly_pay(job)
    needs = f"{rule.currency} {rule.minimum:,.0f} per {rule.period}"
    if offer is None or offer[1] != rule.currency:
        fit.unknown.append(f"pay not stated; your minimum here is {needs}")
    elif offer[0] < floor:
        reason = f"pays below your minimum of {needs}"
        (fit.blockers if rule.strength == "must" else fit.against).append(reason)


def _check_exclusions(fit: Fit, job: Job, search: JobSearch) -> None:
    company = dedupe_key(job.company, "")
    if any(company == dedupe_key(c, "") for c in search.exclude_companies):
        fit.blockers.append(f"you excluded {job.company}")
    if not search.exclude_keywords:
        return
    text = f" {' '.join(tokens(f'{job.title} {job.description or ""}'))} "
    for keyword in search.exclude_keywords:
        if f" {' '.join(tokens(keyword))} " in text:
            fit.blockers.append(f"mentions '{keyword}', which you excluded")


def evaluate(
    job: Job,
    search: JobSearch,
    skills: list[str],
    similarity: float | None = None,
    today: date | None = None,
) -> Fit:
    title = title_match(job.title, search.roles)
    search = for_job(search, job.title, job.employment_types)
    place = location_fit(job.locations, work_mode(job), search)
    level = level_fit(search, job.title, job.experience, job.description)
    fit = Fit(0, title, place, level)
    if place.status == "elsewhere":
        firm = search.locations.strength == "must"
        (fit.blockers if firm else fit.ruled_out).append("outside the places you listed")
    elif place.status == "unknown":
        fit.unknown.append("location unclear")
    if level.status in ("too_senior", "too_junior"):
        firm = search.seniority.strength == "must"
        reason = f"{level.status.replace('_', ' ')}: {level.note}"
        (fit.blockers if firm else fit.ruled_out).append(reason)
    elif level.status == "unknown":
        fit.unknown.append("experience not stated")
    _check_choice(fit, search.employment_types, employment(job), "employment type")
    remote = is_remote(job.locations, work_mode(job))
    mode = "remote" if remote else work_mode(job)
    _check_choice(fit, search.work_modes, [mode] if mode else [], "work mode")
    if search.companies and search.companies.strength == "must":
        _check_choice(fit, search.companies, [job.company], "company")
    _check_pay(fit, job, search)
    _check_exclusions(fit, job, search)
    if not job.description:
        fit.unknown.append("no description yet")
    age = (today or date.today()) - job.posted_at if job.posted_at else None
    if age and age.days > OLD_AFTER_DAYS:
        fit.unknown.append(f"posted {age.days} days ago; may be filled")

    fit.skills = matched_skills(skills, f"{job.title}\n{job.description or ''}")
    if (
        job.description
        and len(fit.skills) < ENOUGH_SKILLS
        and not related(job.title, job.description, search.roles)
    ):
        fit.ruled_out.append("different work: the advert never mentions your field")
    parts: dict[str, float | None] = {
        "title": title,
        "skills": min(1.0, len(fit.skills) / 6) if job.description else None,
        "similarity": similarity,
        "location": {"match": 1 / (1 + place.rank / 2), "unknown": 0.4, "elsewhere": 0.0}[
            place.status
        ],
        "freshness": max(0.0, 1 - age.days / 30) if age else None,
    }
    total = sum(w * (_UNSAID[k] if parts[k] is None else parts[k]) for k, w in _WEIGHTS.items())
    total /= sum(_WEIGHTS.values())
    total *= {"stretch": 0.85, "too_senior": 0.5, "too_junior": 0.5}.get(level.status, 1)
    if search.companies and job.company.casefold() in {
        c.casefold() for c in search.companies.values
    }:
        total += 0.1
    fit.score = round(total, 4)
    return fit
