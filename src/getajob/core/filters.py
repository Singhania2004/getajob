"""Narrow what is shown. Filters only read saved results, so they never cost a new review."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import TYPE_CHECKING

from getajob.core.match.fit import employment, yearly_pay
from getajob.core.match.mode import maybe_remote, work_mode
from getajob.core.match.places import covered_by, is_remote, near, parse_place
from getajob.core.search.schema import JobSearch

if TYPE_CHECKING:
    from getajob.core.shortlist import Entry

REMOTE = "remote"
ONLY = "only:"  # "only:Leeds, UK" leaves out the towns around it


@dataclass
class JobFilter:
    """``where`` holds alternatives ("remote", or a place and its surroundings); the rest add up."""

    where: list[str] = field(default_factory=list)
    mode: str = ""
    kind: str = ""
    pay: bool = False
    days: int = 0
    verdict: str = ""
    new: bool = False

    def __bool__(self) -> bool:
        return any((self.where, self.mode, self.kind, self.pay, self.days, self.verdict, self.new))

    def _in_place(self, entry: Entry) -> bool:
        job = entry.job
        for place in self.where:
            if place == REMOTE:
                if is_remote(job.locations, work_mode(job)) or maybe_remote(job):
                    return True
            elif place.startswith(ONLY):
                if covered_by([place.removeprefix(ONLY)], job.locations):
                    return True
            elif near(place, job.locations):
                return True
        return not self.where

    def allows(self, entry: Entry, today: date | None = None) -> bool:
        job = entry.job
        since = (today or date.today()) - timedelta(days=self.days)
        return (
            self._in_place(entry)
            and (not self.mode or work_mode(job) == self.mode)
            and (not self.kind or self.kind in employment(job))
            and (not self.pay or yearly_pay(job) is not None)
            and (not self.days or bool(job.posted_at and job.posted_at >= since))
            and (not self.verdict or entry.verdict == self.verdict)
            and (not self.new or entry.is_new)
        )


def place_choices(searches: list[JobSearch]) -> list[tuple[str, str]]:
    """(value, label) pairs from the places in the user's own searches."""
    choices = [(REMOTE, "Remote")]
    covered: list[str] = []
    wide = [s.everywhere() for s in searches]
    for place in dict.fromkeys(p for s in wide if s.locations for p in s.locations.values):
        parsed = parse_place(place)
        name = place.split(",")[0].strip()
        if not (parsed.cities or parsed.regions):
            choices.append((place, f"Anywhere in {name}"))
        elif not any(near(c, [place]) for c in covered):
            covered.append(place)
            choices += [(place, f"{name} and nearby"), (ONLY + place, f"{name} only")]
    return choices
