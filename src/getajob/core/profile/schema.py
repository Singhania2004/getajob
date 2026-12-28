"""Profile schema. The same models describe tool input and the stored profile."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

SourceName = Literal["resume", "github", "portfolio", "user"]


class _Model(BaseModel):
    # A typo in a hand-edited profile.yaml should be an error, not silently dropped data.
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Evidence(_Model):
    source: SourceName = Field(
        description="Where the quote comes from. 'user' = the user said it in conversation."
    )
    quote: str = Field(min_length=1, description="Verbatim excerpt of the ingested source text.")


class ConflictOption(_Model):
    source: SourceName
    value: str | None = Field(
        default=None,
        description="What this source gives for the field, spelled as in the quote. Null if it "
        "only contradicts the other value without offering its own.",
    )
    quote: str = Field(min_length=1, description="Verbatim excerpt showing it.")


class Conflict(_Model):
    """A disagreement between sources about one field. The server decides which value is used."""

    field: Literal[
        "name", "title", "company", "institution", "degree", "location",
        "start", "end", "score", "date", "links", "text", "summary",
    ]  # fmt: skip
    options: list[ConflictOption] = Field(min_length=2)
    decision: str | None = Field(default=None, description="Set by the server; leave out.")


class Item(_Model):
    id: str | None = Field(
        default=None,
        description="Stable ID assigned by the server. Omit for new items; keep for existing ones.",
    )
    evidence: list[Evidence] = Field(default_factory=list)
    conflicts: list[Conflict] = Field(default_factory=list)


class Bullet(Item):
    text: str = Field(min_length=1)


class Skill(Item):
    name: str = Field(min_length=1, description="Spelled as in the source.")
    category: str | None = None


class Experience(Item):
    title: str = Field(min_length=1)
    company: str = Field(min_length=1)
    location: str | None = None
    start: str | None = Field(default=None, description="As written in the source: 'Jan 2026'.")
    end: str | None = None
    bullets: list[Bullet] = Field(default_factory=list)


class Project(Item):
    name: str = Field(min_length=1)
    summary: str | None = None
    date: str | None = None
    tech: list[str] = Field(default_factory=list)
    links: list[str] = Field(default_factory=list)
    bullets: list[Bullet] = Field(default_factory=list)


class Education(Item):
    institution: str = Field(min_length=1)
    degree: str | None = None
    location: str | None = None
    start: str | None = None
    end: str | None = None
    score: str | None = None


class Achievement(Item):
    text: str = Field(min_length=1)
    date: str | None = None


class Basics(_Model):
    name: str = Field(min_length=1)
    headline: str | None = None
    email: str | None = None
    phone: str | None = None
    location: str | None = None
    links: list[str] = Field(default_factory=list)
    summary: str | None = None


class Profile(_Model):
    basics: Basics
    skills: list[Skill] = Field(default_factory=list)
    experience: list[Experience] = Field(default_factory=list)
    projects: list[Project] = Field(default_factory=list)
    education: list[Education] = Field(default_factory=list)
    achievements: list[Achievement] = Field(default_factory=list)
    lacks: list[str] = Field(
        default_factory=list, description="What the user said they do not have. Never ask again."
    )

    def items(self) -> list[Item]:
        """Every item that carries an ID, bullets included."""
        out: list[Item] = [*self.skills, *self.education, *self.achievements]
        for parent in (*self.experience, *self.projects):
            out += [parent, *parent.bullets]
        return out


class Fact(_Model):
    """One thing the user confirmed in conversation."""

    text: str = Field(min_length=1, max_length=300, description="A skill's name, or a resume line.")
    quote: str = Field(min_length=1, description="The user's own words, which must contain it.")
    entry_id: str | None = Field(
        default=None, description="The experience or project a resume line belongs to."
    )
    category: str | None = Field(default=None, description="For a skill: an existing category.")
