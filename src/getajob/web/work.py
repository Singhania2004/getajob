"""The pages and buttons that build the profile, define searches and start the AI."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.routing import Route

from getajob.ai import steps
from getajob.ai.provider import ClaudeCode
from getajob.ai.worker import Worker
from getajob.config import Settings, save_links
from getajob.core import schedule, shortlist, skill_gaps
from getajob.core.apply import service as applying
from getajob.core.profile.ingest import IngestError, find_resume
from getajob.core.profile.schema import (
    Achievement,
    Bullet,
    Education,
    Experience,
    Profile,
    Project,
    Skill,
)
from getajob.core.profile.store import ProfileError, load_profile
from getajob.core.search.questions import review
from getajob.core.search.schema import Choice, JobSearch
from getajob.core.search.store import SearchError, delete_search, load_searches

MAX_RESUME = 10_000_000
MAX_TEXT = 4000
STATUS_KEPT = 300  # seconds; asking takes about one
_BUSY = "The AI is still working on something else. Wait for it, or stop it."
# Field, label. Lists are edited as one entry per line.
BASICS = [
    ("name", "Name"), ("headline", "Headline"), ("email", "Email"), ("phone", "Phone"),
    ("location", "Location"), ("links", "Links"), ("summary", "Summary"),
]  # fmt: skip
SECTIONS: dict[str, tuple[str, type, list[tuple[str, str]]]] = {
    "experience": ("Experience", Experience, [
        ("title", "Title"), ("company", "Company"), ("location", "Location"),
        ("start", "Start"), ("end", "End"),
    ]),
    "projects": ("Projects", Project, [
        ("name", "Name"), ("summary", "Summary"), ("date", "Date"), ("tech", "Technologies"),
        ("links", "Links"),
    ]),
    "education": ("Education", Education, [
        ("institution", "Institution"), ("degree", "Degree"), ("location", "Location"),
        ("start", "Start"), ("end", "End"), ("score", "Score"),
    ]),
    "achievements": ("Achievements", Achievement, [("text", "Text"), ("date", "Date")]),
}  # fmt: skip
_LISTS = {"links", "tech"}
_WISHES = {
    "employment_types": "Type", "seniority": "Level", "locations": "Where",
    "work_modes": "Work mode", "skills": "Skills to use", "industries": "Industries",
    "companies": "Companies you'd love",
}  # fmt: skip


def _lines(text: str) -> list[str]:
    return list(dict.fromkeys(x.strip() for x in text.splitlines() if x.strip()))


def _value(form: Any, name: str) -> Any:
    text = str(form.get(name, "")).strip()[:MAX_TEXT]
    return _lines(text) if name in _LISTS else text or None


def _bullets(form: Any, old: list[Bullet]) -> list[Bullet]:
    kept = []
    for b in old:
        if text := str(form.get(f"bullet:{b.id}", b.text)).strip()[:MAX_TEXT]:
            kept.append(b if text == b.text else b.model_copy(update={"text": text}))
    return kept + [Bullet(text=x) for x in _lines(str(form.get("new_bullets", ""))[:MAX_TEXT])]


def _wishes(search: JobSearch) -> list[tuple[str, str]]:
    """A search in the user's terms. Only what was discussed appears."""
    out = []
    for name, label in _WISHES.items():
        if (choice := getattr(search, name)) is None:
            continue
        by = "; " if name == "locations" else ", "
        text = by.join(v.replace("_", "-") for v in choice.values) or "no preference"
        notes = ["must"] * (choice.strength == "must") + ["assumed"] * (choice.basis == "assumed")
        out.append((label, text + (f" ({', '.join(notes)})" if notes else "")))
        if name == "locations":
            for rule in search.places_by_type:
                kinds = ", ".join(t.replace("_", "-") for t in rule.types)
                out.append((f"Where, for {kinds}", "; ".join(rule.values)))
    if (pay := search.salary) is not None:
        text = f"{pay.minimum:,.0f} {pay.currency} a {pay.period}" if pay.minimum else "no minimum"
        apart = [*pay.except_locations, *pay.except_work_modes, *pay.except_types]
        text += f"; does not apply to {'; '.join(apart)}" if apart else ""
        out.append(("Minimum pay", text + (" (must)" if pay.strength == "must" else "")))
    for label, text in (
        ("Available", search.start), ("Work permit", search.work_authorization),
        ("Notes", search.notes),
    ):  # fmt: skip
        if text:
            out.append((label, text))
    return out


def _save_resume(settings: Settings, name: str, content: bytes) -> None:
    """The newest file is the one used. An existing file is never overwritten."""
    kind = Path(name).suffix.lower()
    if kind not in (".pdf", ".docx"):
        raise IngestError("Choose a PDF or Word (.docx) file.")
    if len(content) > MAX_RESUME:
        raise IngestError("That file is larger than 10 MB.")
    stem = re.sub(r"[^\w -]+", "", Path(name.replace("\\", "/")).stem).strip()[:60] or "resume"
    settings.resume_dir.mkdir(parents=True, exist_ok=True)
    target, n = settings.resume_dir / f"{stem}{kind}", 2
    while target.exists() and target.read_bytes() != content:
        target, n = settings.resume_dir / f"{stem} ({n}){kind}", n + 1
    target.write_bytes(content)


def routes(
    settings: Settings,
    worker: Worker,
    render: Callable[..., HTMLResponse],
    back: Callable[..., RedirectResponse],
) -> list[Route]:
    known: list[Any] = []  # when the AI was last checked, and the result

    def begin(request: Request, work: Callable[[steps.Run], str], link: str, stay: str) -> Any:
        """Start the AI and return to the page the user was on."""
        started = worker.start(work, link)
        return back(request, {"next": stay}, "" if started else _BUSY)

    def posted(handler: Callable[[Request, Any], Any]) -> Callable:
        async def endpoint(request: Request) -> Any:
            async with request.form(max_files=1, max_fields=300) as form:
                fields = form
                if (upload := form.get("resume")) and not isinstance(upload, str):
                    content = await upload.read(MAX_RESUME + 1)
                    fields = dict(form) | {"resume": (upload.filename or "", content)}
                return await run_in_threadpool(handler, request, fields)

        return endpoint

    def ai_status() -> tuple[bool, str]:
        if not known or not known[1][0] or time.monotonic() - known[0] > STATUS_KEPT:
            known[:] = [time.monotonic(), ClaudeCode(settings).status()]
        return known[1]

    # --- profile -----------------------------------------------------------------------

    def profile_page(request: Request) -> HTMLResponse:
        problem, profile = "", None
        try:
            profile, _ = load_profile(settings)
        except ProfileError as exc:
            problem = str(exc)
        try:
            resume = find_resume(settings).name
        except IngestError:
            resume = ""
        skills: dict[str, list[str]] = {}
        for skill in profile.skills if profile else []:
            skills.setdefault(skill.category or "", []).append(skill.name)
        ready, ai = ai_status()
        return render(
            "profile.html", view="profile", here="/profile", profile=profile, problem=problem,
            resume=resume,
            github=settings.github_username or "", portfolio=settings.portfolio_url or "",
            basics=BASICS, sections=SECTIONS, lists=_LISTS, skills=skills, ai_ready=ready, ai=ai,
            message=request.query_params.get("message", ""),
        )  # fmt: skip

    def build(request: Request, form: Any) -> Any:
        if worker.running:
            return back(request, {"next": "/profile"}, _BUSY)
        github = str(form.get("github", "")).strip()[:200]
        portfolio = str(form.get("portfolio", "")).strip()[:500]
        if portfolio and urlsplit(portfolio).scheme not in ("http", "https"):
            portfolio = f"https://{portfolio}"
        try:
            upload = form.get("resume")
            if isinstance(upload, tuple) and upload[1]:
                _save_resume(settings, *upload)
            find_resume(settings)
        except IngestError as exc:
            text = str(exc) if form.get("resume") else "Choose your resume first."
            return back(request, {"next": "/profile"}, text)
        links = (github or None, portfolio or None)
        if links != (settings.github_username, settings.portfolio_url):
            save_links(settings, *links)
        return begin(
            request, lambda run: steps.build_profile(settings, run), "/profile", "/profile"
        )

    def edit(request: Request, form: Any) -> Any:
        kind, item_id = str(form.get("kind", "")), str(form.get("id", ""))

        def change(profile: Profile) -> None:
            if kind == "basics":
                for name, _ in BASICS:
                    setattr(profile.basics, name, _value(form, name))
            elif kind == "skills":
                old = {s.name: s for s in profile.skills}
                groups = zip(form.getlist("category"), form.getlist("names"), strict=False)
                wanted = {n: str(c).strip() for c, names in groups for n in _lines(str(names))}
                profile.skills = [old.get(n) or Skill(name=n) for n in wanted]
                for skill in profile.skills:
                    skill.category = wanted[skill.name] or None
            elif kind == "lacks":
                profile.lacks = _lines(str(form.get("lacks", "")))
            elif kind in SECTIONS:
                _, model, fields = SECTIONS[kind]
                items = getattr(profile, kind)
                item = next((i for i in items if i.id == item_id), None)
                if item_id and item is None:
                    raise ProfileError("That entry no longer exists.")
                if form.get("remove"):
                    items.remove(item)
                    return
                values = {name: _value(form, name) for name, _ in fields}
                if not values[fields[0][0]] or (kind == "experience" and not values["company"]):
                    raise ProfileError("Not saved: the first fields cannot be empty.")
                item_or_new = item or model(**{k: v for k, v in values.items() if v})
                for name, value in values.items():
                    setattr(item_or_new, name, value)
                if hasattr(item_or_new, "bullets"):
                    item_or_new.bullets = _bullets(form, item_or_new.bullets)
                if item is None:
                    items.append(item_or_new)

        try:
            shortlist.edit_profile(settings, change)
            text = "Saved."
        except ProfileError as exc:
            text = str(exc)
        return back(request, {"next": "/profile"}, text)

    # --- searches ----------------------------------------------------------------------

    def searches_page(request: Request) -> HTMLResponse:
        found = [
            {"search": s, "wishes": _wishes(s), "review": review(s)}
            for s in load_searches(settings)
        ]
        has_profile = load_profile(settings)[0] is not None
        return render(
            "searches.html", view="searches", here="/searches", searches=found,
            has_profile=has_profile,
            can_schedule=schedule.available(), daily_at=schedule.status(),
            message=request.query_params.get("message", ""),
        )  # fmt: skip

    def describe(request: Request, form: Any) -> Any:
        text = str(form.get("text", "")).strip()[:MAX_TEXT]
        search_id = str(form.get("id", "")) or None
        if not text:
            return back(request, {"next": "/searches"}, "Write something first.")
        return begin(
            request, lambda run: steps.define_search(settings, run, text, search_id),
            "/searches", "/searches",
        )  # fmt: skip

    def change_search(request: Request, form: Any) -> Any:
        action, search_id = str(form.get("action", "")), request.path_params["search_id"]
        text = "Saved."
        try:
            if action == "delete":
                delete_search(settings, search_id)
                return back(request, {"next": "/searches"}, "Deleted.")
            search = next((s for s in load_searches(settings) if s.id == search_id), None)
            if search is None:
                raise SearchError("That search no longer exists.")
            if action == "pause":
                search.active = not search.active
                text = "Resumed." if search.active else "Paused."
            elif action == "open":  # the remaining questions do not matter to the user
                for gap in review(search)["ask_now"]:
                    for name in gap["fields"]:
                        setattr(search, name, Choice(values=[]))
            elif action == "edit":
                roles = _lines(str(form.get("roles", "")))
                if not roles:
                    raise SearchError("Not saved: at least one job title is needed.")
                search.name = str(form.get("name", "")).strip()[:100] or search.name
                search.roles = roles
                for name in ("exclude_companies", "exclude_keywords"):
                    setattr(search, name, _lines(str(form.get(name, ""))))
            result = shortlist.change_search(
                settings, JobSearch.model_validate(search.model_dump())
            )
            if again := result.get("readings", {}).get("to_repeat"):
                text += f" {again} jobs need to be read again because of this change."
        except SearchError as exc:
            text = str(exc)
        except ValueError as exc:
            text = f"Not saved: {exc}"
        return back(request, {"next": "/searches"}, text)

    def daily(request: Request, form: Any) -> Any:
        try:
            if form.get("action") == "off":
                schedule.turn_off(settings)
                text = "The daily search is off."
            else:
                at = schedule.turn_on(settings, str(form.get("at", ""))[:10])
                text = f"Done. New jobs are looked for every day at {at}."
        except schedule.ScheduleError as exc:
            text = str(exc)
        return back(request, {"next": "/searches"}, text)

    # --- skills to learn ---------------------------------------------------------------

    def skills_page(request: Request) -> HTMLResponse:
        return render(
            "skills.html", view="skills", here="/skills", **skill_gaps.view(settings),
            message=request.query_params.get("message", ""),
        )  # fmt: skip

    def find_gaps(request: Request, form: Any) -> Any:
        return begin(
            request, lambda run: steps.find_skill_gaps(settings, run), "/skills", "/skills"
        )

    # --- reviewing and applying --------------------------------------------------------

    def review_new(request: Request, form: Any) -> Any:
        where = [str(w)[:100] for w in form.getlist("where")[:10]] or None
        stay = str(form.get("next") or "/")
        return begin(request, lambda run: steps.review_jobs(settings, run, where), "/", stay)

    def prepare(request: Request, form: Any) -> Any:
        job_id = request.path_params["job_id"]
        return begin(
            request, lambda run: steps.prepare(settings, run, job_id),
            f"/job/{job_id}/application", f"/job/{job_id}",
        )  # fmt: skip

    def answers(request: Request, form: Any) -> Any:
        job_id = request.path_params["job_id"]
        page = f"/job/{job_id}/application"
        found = applying.view(settings, job_id) or {}
        said, lacks = [], []
        for n, need in enumerate(found.get("needs", [])):
            if need["state"] != "missing":
                continue
            if form.get(f"no:{n}"):
                lacks.append(need["need"])
            elif text := str(form.get(f"answer:{n}", "")).strip()[:1000]:
                said.append((need["question"] or need["need"], text))
        if not said and not lacks:
            return back(request, {"next": page}, "Answer at least one question first.")
        return begin(
            request,
            lambda run: steps.answer_and_prepare(settings, run, job_id, said, lacks),
            page, page,
        )  # fmt: skip

    def stop(request: Request, form: Any) -> Any:
        worker.stop()
        return back(request, form)

    def state(request: Request) -> JSONResponse:
        return JSONResponse(worker.state())

    def post(path: str, handler: Callable[[Request, Any], Any]) -> Route:
        return Route(path, posted(handler), methods=["POST"])

    return [
        Route("/profile", profile_page),
        post("/profile/build", build),
        post("/profile/edit", edit),
        Route("/searches", searches_page),
        post("/searches", describe),
        post("/searches/{search_id}", change_search),
        post("/daily", daily),
        Route("/skills", skills_page),
        post("/skills", find_gaps),
        post("/ai/review", review_new),
        post("/ai/stop", stop),
        Route("/ai/status", state),
        post("/job/{job_id:int}/prepare", prepare),
        post("/job/{job_id:int}/answers", answers),
    ]
