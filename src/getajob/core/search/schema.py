"""A saved job search. Nothing here assumes a country, industry or career stage."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
EmploymentType = Literal[
    "internship", "full_time", "part_time", "contract", "freelance", "temporary", "apprenticeship"
]
WorkMode = Literal["remote", "hybrid", "onsite"]
Seniority = Literal["student", "entry", "mid", "senior", "lead", "manager", "executive"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class _Preference(_Model):
    strength: Literal["must", "prefer"] = Field(
        default="prefer", description="'must' hides jobs that fail it; 'prefer' only ranks them."
    )
    basis: Literal["stated", "assumed"] = Field(
        default="stated",
        description="'stated' if the user said it; 'assumed' if you inferred it, e.g. from the "
        "profile. Assumptions can never be 'must'.",
    )

    @model_validator(mode="after")
    def _no_assumed_must(self):
        if self.strength == "must" and self.basis == "assumed":
            raise ValueError("an assumed preference cannot be 'must'; ask the user or use 'prefer'")
        return self


class Choice[T](_Preference):
    values: list[T] = Field(
        default_factory=list,
        description="Any of these is acceptable. An empty list means the user has no preference; "
        "omit the whole field if it has not been discussed.",
    )

    @model_validator(mode="after")
    def _no_empty_must(self):
        if not self.values and self.strength == "must":
            raise ValueError("'must' needs at least one value")
        return self


class Salary(_Preference):
    minimum: float | None = Field(default=None, gt=0, description="Null: no minimum.")
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$", description="ISO code.")
    period: Literal["hour", "month", "year"] | None = None
    except_locations: list[Text] = Field(
        default_factory=list,
        description="Places where the minimum does not apply. For 'elsewhere only above X', set "
        "the minimum and list the places that are fine at any pay.",
    )
    except_work_modes: list[WorkMode] = Field(default_factory=list)
    except_types: list[EmploymentType] = Field(default_factory=list)

    @model_validator(mode="after")
    def _complete(self):
        if self.minimum and not (self.currency and self.period):
            raise ValueError("a minimum salary needs a currency and a period")
        return self


class JobSearch(_Model):
    id: str | None = Field(default=None, description="Assigned by the server. Omit when new.")
    name: Text = Field(description="Short label, e.g. 'Remote data internships'.")
    active: bool = True
    request: Text = Field(
        description="What the user asked for, in their own words. Append later clarifications."
    )
    roles: list[Text] = Field(
        min_length=1,
        description="Job titles to search for. Include the synonyms and "
        "level variants employers put in titles, e.g. an intern title if internships are wanted.",
    )
    employment_types: Choice[EmploymentType] | None = None
    seniority: Choice[Seniority] | None = None
    locations: Choice[Text] | None = Field(
        default=None,
        description="'City, Country', region or country, most wanted first. "
        "For remote work: where the user can work from.",
    )
    work_modes: Choice[WorkMode] | None = None
    salary: Salary | None = None
    skills: Choice[Text] | None = Field(
        default=None, description="Skills the user WANTS to use; not everything they know."
    )
    industries: Choice[Text] | None = None
    companies: Choice[Text] | None = None
    start: Text | None = Field(default=None, description="Availability, e.g. 'from June'.")
    work_authorization: Text | None = Field(
        default=None, description="E.g. 'needs visa sponsorship outside the EU'."
    )
    exclude_companies: list[Text] = Field(default_factory=list)
    exclude_keywords: list[Text] = Field(
        default_factory=list, description="Dealbreakers the user stated, e.g. 'night shift'."
    )
    notes: Text | None = Field(default=None, description="Anything that fits nowhere else.")

    @model_validator(mode="after")
    def _no_contradiction(self):
        wanted = {c.casefold() for c in self.companies.values} if self.companies else set()
        if both := wanted & {c.casefold() for c in self.exclude_companies}:
            raise ValueError(f"companies both wanted and excluded: {sorted(both)}")
        return self
