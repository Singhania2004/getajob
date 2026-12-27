"""The quick read: a short extract of every remaining job, and a one-line answer to check."""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, Field

from getajob.core.jobs.models import Job
from getajob.core.match.review import job_facts
from getajob.core.profile.grounding import normalize, unsupported_tokens
from getajob.core.profile.schema import Profile
from getajob.core.search.schema import JobSearch

EXTRACT_CHARS = 1600
PASS_MARK = 3  # out of 5
_TELLING = re.compile(
    r"years?\b|yrs\b|experience|degree|diploma|bachelor|master|graduat|licen[cs]e|certif|must\b|"
    r"requir|mandatory|minimum|qualif|proficien|knowledge of|skills|stipend|salary|\bpay\b|"
    r"intern|fresher|trainee|language|visa|shift|travel|you will|responsib",
    re.I,
)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Unmet(_Model):
    need: str = Field(min_length=1, max_length=120, description="A must-have the user lacks.")
    quote: str = Field(min_length=1, description="Verbatim from that job's text.")


class QuickRead(_Model):
    job_id: int
    fit: int = Field(
        ge=1, le=5,
        description="5 = exactly the work and level wanted; 3 = could suit; 1 = different work.",
    )  # fmt: skip
    reason: str = Field(min_length=1, max_length=160, description="One short, plain sentence.")
    unmet: list[Unmet] = Field(
        default_factory=list, max_length=3,
        description="Only stated must-haves the user clearly lacks; not nice-to-haves.",
    )  # fmt: skip
    unclear: bool = Field(default=False, description="True if the text is too thin to judge.")

    @property
    def points(self) -> int:
        """Sets the order of full reviews: each unmet must-have costs a point."""
        return max(1, self.fit - len(self.unmet))

    @property
    def promoted(self) -> bool:
        """Worth a full review. When in doubt, yes.

        Unmet needs do not count here: compared with full reviews, a cheap model names some
        wrongly, which would drop good jobs.
        """
        return self.unclear or self.fit >= PASS_MARK


def extract(job: Job) -> str:
    """The lines that decide whether a job fits; the start of the advert if none stand out."""
    lines = [line.strip()[:220] for line in job_facts(job).splitlines() if line.strip()]
    facts = 2 + len(job.locations) + len(job.employment_types)
    head, body = lines[: facts + 3], lines[facts + 3 :]
    telling = [line for line in body if _TELLING.search(line)]
    return "\n".join(head + (telling if len(telling) >= 3 else body))[:EXTRACT_CHARS]


def candidate_brief(profile: Profile, search: JobSearch) -> str:
    """Everything the quick read needs to know about the user, without contact details."""
    lines = [f"Wants: {search.request}", f"Roles: {', '.join(search.roles)}"]
    if search.notes:
        lines.append(f"Notes: {search.notes}")
    if search.seniority and search.seniority.values:
        lines.append(f"Level: {', '.join(search.seniority.values)}")
    lines.append(f"Skills: {', '.join(s.name for s in profile.skills)}")
    lines += [f"Worked: {e.title}, {e.company}, {e.start} to {e.end}" for e in profile.experience]
    lines += [
        f"Studied: {e.degree or 'course'}, {e.institution}, {e.start} to {e.end}"
        for e in profile.education
    ]
    lines += [f"Project: {(p.summary or p.name)[:140]}" for p in profile.projects[:8]]
    return "\n".join(lines)


def check_quick_read(read: QuickRead, job: Job, brief: str) -> tuple[QuickRead, list[str]]:
    """An invented quote is an error. An unsupported reason is only replaced: the rating stands."""
    posting = normalize(job_facts(job))
    errors = [
        f"job {read.job_id}: quote is not in the posting: {u.quote!r}"
        for u in read.unmet
        if normalize(u.quote) not in posting
    ]
    support = f"{posting}\n{normalize(brief)}"
    if unsupported_tokens(read.reason, support):
        read = read.model_copy(update={"reason": "No checked reason was given."})
    for u in read.unmet:
        if unsupported_tokens(u.need, support):
            errors.append(f"job {read.job_id}: {u.need!r} names something not in the posting.")
    return read, errors
