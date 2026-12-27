"""Claude's review of a job: what it must contain, how it is checked, and how it is scored."""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from getajob.core.jobs.models import Job
from getajob.core.profile.grounding import normalize, unsupported_tokens
from getajob.core.profile.schema import Profile
from getajob.core.search.schema import JobSearch

_WEIGHTS = {"role": 30, "skills": 35, "experience": 20, "preferences": 15}
_VALUES = {"strong": 1.0, "partial": 0.5, "weak": 0.0}


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Rating(_Model):
    rating: Literal["strong", "partial", "weak", "unknown"] = Field(
        description="'unknown' when the posting does not say. Do not guess."
    )
    reason: str = Field(min_length=1, max_length=300, description="One plain sentence to the user.")
    job_quote: str | None = Field(
        default=None, description="Verbatim from the posting. Required unless 'unknown'."
    )
    profile_ids: list[str] = Field(
        default_factory=list, description="Profile items that support the rating."
    )


class Concern(_Model):
    text: str = Field(min_length=1, max_length=200)
    quote: str = Field(min_length=1, description="Verbatim from the posting.")


class JobReview(_Model):
    job_id: int
    summary: str = Field(max_length=300, min_length=1, description="What the job is and why (not).")
    role: Rating = Field(description="Is this the kind of work the user asked for?")
    skills: Rating = Field(description="Required skills against the profile.")
    experience: Rating = Field(description="Required years and level against the profile.")
    preferences: Rating | None = Field(
        default=None, description="Leave out: the server checks place, pay and job type."
    )
    gaps: list[str] = Field(
        default_factory=list, max_length=6, description="Requirements the profile does not show."
    )
    concerns: list[Concern] = Field(
        default_factory=list, max_length=4,
        description="Red flags: fees, vague employer, unpaid work, contradictions, or a clash with "
        "the user's notes.",
    )  # fmt: skip

    def ratings(self) -> dict[str, Rating]:
        return {name: getattr(self, name) for name in ("role", "skills", "experience")}


def job_facts(job: Job) -> str:
    """Everything the posting says, which is all a review may quote from."""
    pay = [job.salary_min, job.salary_max, job.salary_currency, job.salary_period]
    parts = [job.title, job.company, *job.locations, job.work_mode, *job.employment_types]
    parts += [job.experience, *(f"{x:.0f}" if isinstance(x, float) else x for x in pay)]
    return "\n".join([p for p in parts if p] + [plain_text(job.description or "")])


def plain_text(text: str) -> str:
    """Without Markdown marks. Quotes are compared this way, as marks get lost in copying."""
    text = re.sub(r"\\(?=[^\w\s]|_)", "", text)
    text = re.sub(r"(?m)^[ \t]*(?:#{1,6}[ \t]+|[-=*_]{3,}[ \t]*$)", "", text)
    text = re.sub(r"(?m)^([ \t]*)[*+][ \t]+", r"\1- ", text)
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"\*+|`+", "", text)).strip()


def _profile_text(profile: Profile) -> str:
    facts = [profile.basics.name, profile.basics.headline or ""]
    for item in profile.items():
        data = item.model_dump(exclude={"id", "evidence", "conflicts", "bullets"})
        facts += [str(x) for v in data.values() if v for x in (v if isinstance(v, list) else [v])]
    return "\n".join(facts)


def check_review(review: JobReview, job: Job, profile: Profile, search: JobSearch) -> list[str]:
    """Every problem found; an empty list means the review may be saved."""
    if not job.description:
        return [f"job {job.id}: has no description yet, so it cannot be reviewed."]
    posting = normalize(job_facts(job))
    known = {i.id for i in profile.items()}
    errors: list[str] = []

    def quoted(quote: str, where: str) -> None:
        if normalize(plain_text(quote)) not in posting:
            errors.append(f"{where}: quote is not in the posting: {quote!r}")

    for name, item in review.ratings().items():
        if item.rating != "unknown" and not item.job_quote:
            errors.append(f"{name}: a job_quote is required unless the rating is 'unknown'.")
        if item.job_quote:
            quoted(item.job_quote, name)
        if missing := [i for i in item.profile_ids if i not in known]:
            errors.append(f"{name}: unknown profile ids {missing}.")
        if name == "skills" and item.rating in ("strong", "partial") and not item.profile_ids:
            errors.append("skills: cite the profile_ids that show these skills.")
    for concern in review.concerns:
        quoted(concern.quote, "concern")

    wishes = f"{search.request}\n{search.notes or ''}\n{' '.join(search.roles)}"
    support = f"{posting}\n{normalize(_profile_text(profile))}\n{normalize(wishes)}"
    texts = [review.summary, *review.gaps, *(c.text for c in review.concerns)]
    texts += [r.reason for r in review.ratings().values()]
    for text in texts:
        if missing := unsupported_tokens(text, support):
            errors.append(f"{missing} in {text!r}: in neither the posting, profile nor request.")
    return [f"job {review.job_id}: {e}" for e in errors]


def verdict(
    review: JobReview, wishes: str, blockers: list[str], against: list[str]
) -> dict[str, Any]:
    """The fixed formula. ``wishes`` is rated by rule, the rest by Claude; code concludes."""
    ratings = {n: r.rating for n, r in review.ratings().items()} | {"preferences": wishes}
    known = {n: _VALUES[r] for n, r in ratings.items() if r != "unknown"}
    weight = sum(_WEIGHTS[n] for n in known)
    score = sum(_WEIGHTS[n] * v for n, v in known.items()) / weight if weight else 0.0
    confidence = "high" if weight >= 95 else "medium" if weight >= 65 else "low"
    result = "apply" if score >= 0.7 else "maybe" if score >= 0.45 else "skip"
    if blockers or review.role.rating == "weak":
        result = "skip"
    elif result == "apply" and (
        against or review.concerns or confidence == "low" or known.get("experience") == 0
    ):
        result = "maybe"
    return {"verdict": result, "score": round(score, 3), "confidence": confidence}
