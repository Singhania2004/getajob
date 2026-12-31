"""What the page's buttons do: gather context, ask the AI, and save through the same checks as MCP.

Nothing here trusts an answer. The save functions in ``core`` reject what the sources do not
support; their errors go back to the AI, and after ``TRIES`` attempts the user is told.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from threading import Event
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from getajob.ai import guidance
from getajob.ai.provider import AIError, Provider, Stopped
from getajob.config import Settings
from getajob.core import shortlist, skill_gaps
from getajob.core.apply import service as applying
from getajob.core.apply.draft import Draft
from getajob.core.files import format_errors
from getajob.core.match.quick import QuickRead
from getajob.core.match.review import JobReview
from getajob.core.profile import ingest, store
from getajob.core.profile.schema import Fact, Profile
from getajob.core.search.questions import review as open_questions
from getajob.core.search.schema import JobSearch
from getajob.core.search.store import SearchError, dump_search, load_searches

log = logging.getLogger("getajob.ai")
TRIES = 3
REVIEWS_AT_ONCE = 5


@dataclass
class Run:
    """One press of a button."""

    ai: Provider
    say: Callable[[str], None] = lambda text: None
    stop: Event = field(default_factory=Event)
    tokens: int = 0

    def ask(self, rules: str, payload: Any, schema: dict[str, Any], quick: bool = False) -> Any:
        if self.stop.is_set():
            raise Stopped
        prompt = json.dumps(payload, ensure_ascii=False, default=str)
        system = f"{rules}\n\n{guidance.DATA}"
        data, used = self.ai.ask(system, prompt, schema, quick, self.stop)
        self.tokens += used
        return data


def _until_valid[M: BaseModel](
    run: Run, rules: str, payload: dict[str, Any], model: type[M],
    save: Callable[[M], dict[str, Any]],
) -> dict[str, Any]:  # fmt: skip
    """Ask, check and save. Errors go back with the rejected answer."""
    schema, errors = model.model_json_schema(), []
    for attempt in range(TRIES):
        if attempt:
            run.say(f"Some of it failed the honesty checks. Correcting, try {attempt + 1}.")
        data = run.ask(rules, payload, schema)
        try:
            result = save(model.model_validate(data))
            errors = result.get("errors") or []
        except ValidationError as exc:
            errors = [format_errors(exc)]
        if not errors:
            return result
        log.info("rejected %s: %s", model.__name__, errors[:10])
        payload = payload | {
            "your_rejected_answer": data, "errors": errors,
            "now": "Fix every error and return the complete answer again.",
        }  # fmt: skip
    raise AIError(
        f"The AI's answer failed the checks {TRIES} times, so nothing was saved. "
        f"The first problem: {str(errors[0])[:300]}"
    )


# --- profile ---------------------------------------------------------------------------


def build_profile(settings: Settings, run: Run) -> str:
    run.say("Reading your resume.")
    ingest.ingest_resume(settings)
    skipped = []
    for name, wanted, read in (
        ("GitHub", settings.github_username, ingest.ingest_github),
        ("your portfolio", settings.portfolio_url, ingest.ingest_portfolio),
    ):
        if wanted:
            run.say(f"Reading {name}.")
            try:
                read(settings)
            except ingest.IngestError as exc:
                skipped.append(f"{name} could not be read ({exc})")
    current, version = store.load_profile(settings)
    payload = {"task": "Build the complete profile.", "sources": ingest.load_sources(settings)}
    if current:
        payload["task"] = "Update this profile. Return all of it: what you leave out is removed."
        payload["current_profile"] = store.dump_profile(current)
    run.say("Building your profile. This can take a few minutes.")
    _until_valid(
        run, guidance.PROFILE, payload, Profile, lambda p: store.save_profile(settings, p, version)
    )
    text = "Your profile is ready. Check it, and correct anything that is wrong."
    return " ".join([text, *(f"{s}." for s in skipped)])


class _Found(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    answer: int = Field(description="The number of the answer it comes from.")
    text: str = Field(min_length=1, max_length=300, description="A skill's name, or a resume line.")
    entry_id: str | None = Field(default=None, description="Where a resume line belongs.")
    category: str | None = Field(default=None, description="For a skill: an existing category.")


class _Answers(BaseModel):
    model_config = ConfigDict(extra="forbid")

    facts: list[_Found] = Field(default_factory=list)
    lacks: list[str] = Field(default_factory=list)


def save_answers(
    settings: Settings, run: Run, said: list[tuple[str, str]], lacks: list[str]
) -> list[str]:
    """``said`` holds (question, the user's answer). Returns what was added to the profile."""
    if not said:
        shortlist.add_answers(settings, [], lacks)
        return []
    profile, _ = store.load_profile(settings)
    if profile is None:
        raise AIError("There is no profile yet. Build it first.")
    entries = [
        {"id": e.id, "name": getattr(e, "name", None) or f"{e.title}, {e.company}"}
        for e in (*profile.experience, *profile.projects)
    ]
    payload = {
        "answers": [{"number": n, "question": q, "answer": a} for n, (q, a) in enumerate(said, 1)],
        "entries": entries,
        "skill_categories": sorted({s.category for s in profile.skills if s.category}),
    }
    added: list[str] = []

    def save(found: _Answers) -> dict[str, Any]:
        if wrong := [f.answer for f in found.facts if not 1 <= f.answer <= len(said)]:
            return {"errors": [f"there is no answer number {wrong}"]}
        # The quote is what was really asked and answered, never the AI's version of it.
        facts = [
            Fact(
                text=f.text, entry_id=f.entry_id, category=f.category,
                quote=" ".join(said[f.answer - 1]),
            )
            for f in found.facts
        ]  # fmt: skip
        result = shortlist.add_answers(settings, facts, [*lacks, *found.lacks])
        if result["saved"]:
            added[:] = [f.text for f in found.facts]
        return result

    run.say("Saving your answers.")
    _until_valid(run, guidance.ANSWERS, payload, _Answers, save)
    return added


# --- searches --------------------------------------------------------------------------


def define_search(settings: Settings, run: Run, text: str, search_id: str | None = None) -> str:
    """Turn the user's words into a search, or change one."""
    searches = load_searches(settings)
    current = next((s for s in searches if s.id == search_id), None)
    if search_id and current is None:
        raise AIError("That search no longer exists.")
    profile, _ = store.load_profile(settings)
    payload: dict[str, Any] = {"user_says": text}
    if profile:
        payload["profile"] = shortlist.profile_brief(profile)
    if current:
        payload["current_search"] = dump_search(current)
        payload["task"] = "Change the current search by what the user says; keep the rest."
        if asked := open_questions(current)["ask_now"]:
            payload["they_were_asked"] = [q["question"] for q in asked]
    result: dict[str, Any] = {}

    def save(search: JobSearch) -> dict[str, Any]:
        search.id = search_id
        search.active = current.active if current else True
        # Kept in the user's own words, whatever the AI made of them.
        search.request = f"{current.request}\n{text}" if current else text
        try:
            result.update(shortlist.change_search(settings, search))
        except SearchError as exc:
            return {"errors": [str(exc)]}
        return result

    run.say("Working out what to search for.")
    _until_valid(run, guidance.SEARCH, payload, JobSearch, save)
    again = result.get("readings", {}).get("to_repeat")
    more = f" {again} jobs need to be read again because of this change." if again else ""
    if result["review"]["ready"]:
        return f"Saved. Check it below, then choose Find new jobs.{more}"
    return f"Saved. A few things are still open: see below.{more}"


# --- reviewing jobs --------------------------------------------------------------------


def _in_batch(
    run: Run, rules: str, context: dict[str, Any], jobs: list[dict[str, Any]],
    model: type[BaseModel], save: Callable[[list], dict[str, Any]], quick: bool,
) -> set[int]:  # fmt: skip
    """Judge these jobs; those that fail the checks get one more try. Returns the failed ids."""
    schema = {
        "type": "object", "additionalProperties": False, "required": ["jobs"],
        "properties": {"jobs": {"type": "array", "items": {"$ref": "#/$defs/Judged"}}},
    }  # fmt: skip
    item = model.model_json_schema()
    schema["$defs"] = item.pop("$defs", {}) | {"Judged": item}
    left, errors = {j["job_id"]: j for j in jobs}, []
    for _ in range(2):
        payload = context | {"jobs": list(left.values())}
        if errors:
            payload["errors_last_time"] = errors
        data = run.ask(rules, payload, schema, quick)
        good, errors, bad = [], [], set()
        for raw in data.get("jobs", []) if isinstance(data, dict) else []:
            try:
                judged = model.model_validate(raw)
            except ValidationError as exc:
                which = raw.get("job_id") if isinstance(raw, dict) else "?"
                errors.append(f"job {which}: {format_errors(exc)}")
                continue
            if judged.job_id in left:  # an advert cannot get another job judged
                good.append(judged)
        for problem in save(good)["errors"]:
            errors.append(problem)
            if found := re.match(r"job (\d+)", problem):
                bad.add(int(found[1]))
        for judged in good:
            if judged.job_id not in bad:
                left.pop(judged.job_id, None)
        if not left:
            break
        log.info("rejected %s: %s", model.__name__, errors[:10])
    return set(left)


def review_jobs(settings: Settings, run: Run, where: list[str] | None = None) -> str:
    """Quick read of everything waiting, then a full review of the best."""
    failed: set[int] = set()
    done = {"read": 0, "reviewed": 0}
    rules = f"Rate every job's fit against the brief.\n{guidance.QUICK}"
    while True:
        queue = shortlist.quick_read_queue(settings, run.ai.batch, where, failed)
        if "error" in queue:
            raise AIError(queue["error"])
        if not (jobs := queue["jobs"]):
            break
        total = done["read"] + len(jobs) + queue["left_after_these"]
        run.say(f"Step 1 of 2, quick read: {done['read']} of {total} jobs done.")
        lost = _in_batch(
            run, rules, {"candidate": queue["candidate"]}, jobs, QuickRead,
            lambda reads: shortlist.save_quick_reads(settings, reads), True,
        )  # fmt: skip
        failed |= lost
        done["read"] += len(jobs) - len(lost)
    unreviewed: set[int] = set()
    while True:
        queue = shortlist.review_queue(settings, REVIEWS_AT_ONCE, where, unreviewed)
        if not (jobs := queue["jobs"]):
            break
        total = done["reviewed"] + len(jobs) + queue["left_after_these"]
        run.say(f"Step 2 of 2, full review: {done['reviewed']} of {total} jobs done.")
        context = {k: queue[k] for k in ("searches", "profile")}
        lost = _in_batch(
            run, guidance.REVIEW, context, jobs, JobReview,
            lambda reviews: shortlist.save_reviews(settings, reviews), False,
        )  # fmt: skip
        unreviewed |= lost
        done["reviewed"] += len(jobs) - len(lost)
    text = f"Read {done['read']} jobs quickly and reviewed {done['reviewed']} in full."
    if count := len(failed | unreviewed):
        text += f" {count} failed the checks and stay under Waiting."
    return text


# --- skills to learn --------------------------------------------------------------------


def find_skill_gaps(settings: Settings, run: Run) -> str:
    payload = skill_gaps.context(settings)
    if "error" in payload:
        raise AIError(payload["error"])
    run.say(f"Comparing {payload['adverts']} adverts with your profile.")
    _until_valid(
        run, guidance.GAPS, payload, skill_gaps.SkillGaps,
        lambda answer: skill_gaps.save(settings, answer),
    )  # fmt: skip
    return "Your skills to learn are ready."


# --- applying --------------------------------------------------------------------------


def prepare(settings: Settings, run: Run, job_id: int) -> str:
    context = applying.draft_context(settings, job_id)

    def save(draft: Draft) -> dict[str, Any]:
        draft.job_id = job_id
        return applying.save_draft(settings, draft)

    run.say(f"Writing your application for {context['title']} at {context['company']}.")
    result = _until_valid(run, guidance.DRAFT, context, Draft, save)
    if problem := result.get("files_error"):
        return f"The application is written, but its files were not made. {problem}"
    asked = " It has questions for you." if result["ask_the_user"] else ""
    return f"Your resume and cover letter for {context['company']} are ready.{asked}"


def answer_and_prepare(
    settings: Settings, run: Run, job_id: int, said: list[tuple[str, str]], lacks: list[str]
) -> str:
    added = save_answers(settings, run, said, lacks)
    text = prepare(settings, run, job_id)
    listed = "; ".join(a.rstrip(".") for a in added)
    return f"Added to your profile: {listed}. {text}" if added else text
