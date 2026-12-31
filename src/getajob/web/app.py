"""A private page on this computer: Today, Saved, Applied, All jobs.

It listens on the loopback address only and rejects requests sent by other websites.
"""

from __future__ import annotations

import hashlib
import logging
import socket
import threading
import webbrowser
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, get_args
from urllib.parse import parse_qs, urlencode, urlsplit

import uvicorn
from jinja2 import Environment, FileSystemLoader
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from getajob.adapters.company_boards import Company
from getajob.ai.provider import get_provider
from getajob.ai.worker import Worker
from getajob.config import Settings
from getajob.core import shortlist, tracker
from getajob.core.apply import service as applying
from getajob.core.apply.render import page_image
from getajob.core.filters import JobFilter, place_choices
from getajob.core.jobs import runs, service
from getajob.core.jobs.discovery import check_open
from getajob.core.jobs.listing import summary
from getajob.core.jobs.models import Job
from getajob.core.jobs.store import tokens
from getajob.core.match.fit import wishes
from getajob.core.match.mode import maybe_remote
from getajob.core.match.review import plain_text
from getajob.core.profile.store import ProfileError
from getajob.core.search.schema import EmploymentType
from getajob.core.search.store import SearchError, load_searches
from getajob.core.shortlist import Entry
from getajob.web import work

log = logging.getLogger("getajob.web")

HERE = Path(__file__).parent
PER_PAGE = 30
VIEWS = {
    "today": "Today",
    "waiting": "Waiting",
    "saved": "Saved",
    "resumes": "Resumes",
    "applied": "Applied",
    "all": "All jobs",
}
GROUPS = {  # every stored job is in exactly one, so the numbers add up
    "worth": ("Worth a look", "Read in full and found worth considering."),
    "unread": ("Not read yet", "Waiting for the AI, or for a description."),
    "weak": ("Weak match", "The AI read these and found different work or another level. Its "
             "reason is on each job. You can still make a resume for any of them."),
    "out": ("Ruled out", "Clearly too senior or outside your places, so the AI was not used on "
            "them. The reason is on each job."),
    "decided": ("You decided", "Jobs you saved, applied to or passed on."),
    "closed": ("Closed", "The advert is gone."),
}  # fmt: skip
COOKIE = "getajob_filters"
_COMPANY_PAGES = set(get_args(Company.model_fields["ats"].annotation))
_CSP = "default-src 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; "
_CSP += "img-src 'self' data:; font-src 'self'; form-action 'self'; "
_CSP += "base-uri 'none'; frame-ancestors 'none'"


def _ago(when: date | datetime | None) -> str | None:
    if when is None:
        return None
    day = when.date() if isinstance(when, datetime) else when
    days = (datetime.now(UTC).date() - day).days
    return "today" if days <= 0 else "yesterday" if days == 1 else f"{days} days ago"


def _safe(url: str | None) -> str | None:
    """Job sites supply these links, so only ordinary web addresses are allowed."""
    return url if url and urlsplit(url).scheme in ("http", "https") else None


def _links(job: Job) -> list[dict[str, str]]:
    """Best place to apply first: the employer's own page, then the boards."""
    links = []
    for p in sorted(job.postings, key=lambda p: (p.source not in _COMPANY_PAGES, not p.apply_url)):
        if p.closed_at is None and (url := _safe(p.apply_url) or _safe(p.url)):
            own = p.source in _COMPANY_PAGES or _safe(p.apply_url)
            links.append({"url": url, "where": "employer site" if own else p.source.capitalize()})
    return links


def _freshness(job: Job) -> str:
    live = [p for p in job.postings if p.closed_at is None]
    if not live:
        return "Closed: the advert is gone"
    latest = max(live, key=lambda p: p.last_seen)
    where = "the employer's page" if latest.source in _COMPANY_PAGES else latest.source.capitalize()
    seen = f"Seen on {where} {_ago(latest.last_seen)}"
    if job.check_result == "open":
        return f"Checked {_ago(job.checked_at)}: still open"
    unsure = job.check_result and _ago(latest.last_seen) != "today"
    return f"{seen}. Could not confirm it is still open" if unsure else seen


def _group(entry: Entry) -> str:
    if entry.for_today:
        return "worth"
    stages = {"decided": "decided", "closed": "closed", "ruled out": "out", "reviewed": "weak",
              "set aside": "weak"}  # fmt: skip
    return stages.get(entry.stage, "unread")


def _card(entry: Entry, rank: int | None = None) -> dict[str, Any]:
    job, app = entry.job, entry.app
    return summary(job) | {
        "rank": rank,
        "verdict": entry.verdict,
        "result": entry.result,
        "review": entry.review,
        "skills": entry.fit.skills[:8],
        "level": entry.fit.level.note,
        "against": entry.fit.objections,
        "stage": entry.stage,
        "read": entry.read,
        "unknown": entry.fit.unknown,
        "wishes": wishes(entry.fit),
        "maybe_remote": maybe_remote(job),
        "links": _links(job),
        "freshness": _freshness(job),
        "is_open": entry.is_open,
        "has_text": bool(job.description),
        "is_new": entry.is_new,
        "posted_ago": _ago(job.posted_at),
        "app": app,
        "due": bool(app and app.follow_up_on and app.follow_up_on <= date.today()),
    }


def _last_search(settings: Settings) -> str:
    """'Last search: today at 09:02, 12 new jobs. These sites refused: LinkedIn.'"""
    if (run := runs.last(settings)) is None:
        return ""
    when = datetime.fromisoformat(run["at"]).astimezone()
    days = (date.today() - when.date()).days
    day = {0: "today", 1: "yesterday"}.get(days, f"{days} days ago")
    text = f"Last search: {day} at {when:%H:%M}, "
    if run["problem"]:
        return f"{text}without success. {run['problem']}"
    text += f"{run['new']} new job{'' if run['new'] == 1 else 's'}."
    if names := run["refused"]:
        more = f" and {run['refused_more']} more" if run["refused_more"] else ""
        text += f" These sites refused: {', '.join(names)}{more}."
    return text


def _filters(request: Request) -> tuple[JobFilter, str]:
    """From the form, else remembered from last time. Unknown values are ignored."""
    raw = request.url.query if "f" in request.query_params else request.cookies.get(COOKIE, "")
    given = parse_qs(raw)

    def one(name: str, allowed: Any) -> str:
        value = given.get(name, [""])[0]
        return value if value in allowed else ""

    chosen = JobFilter(
        where=[w[:100] for w in given.get("where", [])[:10]],
        mode=one("mode", ("remote", "hybrid", "onsite")),
        kind=one("kind", get_args(EmploymentType)),
        pay=one("pay", ("1",)) == "1",
        days=int(one("days", ("3", "7", "14", "30")) or 0),
        verdict=one("verdict", ("apply", "maybe", "skip")),
        new=one("new", ("1",)) == "1",
    )
    values = [("where", w) for w in chosen.where]
    values += [("mode", chosen.mode), ("kind", chosen.kind), ("verdict", chosen.verdict)]
    values += [("pay", "1" if chosen.pay else ""), ("days", str(chosen.days or ""))]
    values += [("new", "1" if chosen.new else "")]
    return chosen, urlencode([(k, v) for k, v in values if v])


class Discovery:
    """At most one search at a time, started from the page."""

    def __init__(self, settings: Settings):
        self.settings, self.lock, self.message = settings, threading.Lock(), ""

    @property
    def running(self) -> bool:
        return self.lock.locked()

    def start(self) -> str:
        if runs.is_running(self.settings):
            return "A search is already running."
        if runs.searched_lately(self.settings):
            return "Already searched within the last hour. Job boards block frequent requests."
        if not self.lock.acquire(blocking=False):
            return "A search is already running."
        self.message = "Searching job boards. This takes about three minutes."
        threading.Thread(target=self._work, daemon=True).start()
        return self.message

    def _work(self) -> None:
        try:
            report = service.discover(self.settings)
            failed = [s for s, r in report["sources"].items() if r.get("errors")]
            self.message = f"Found {report['new_jobs']} new jobs."
            if closed := report["still_open"]["closed"]:
                self.message += f" Removed {closed} from Today that have closed."
            if failed:
                self.message += f" Some sources had problems: {', '.join(failed)}."
        except (SearchError, ProfileError) as exc:
            self.message = str(exc)
        except Exception:
            log.exception("search from the page failed")
            self.message = "The search failed. Details are in data/logs."
        finally:
            self.lock.release()


def create_app(settings: Settings) -> Starlette:
    env = Environment(loader=FileSystemLoader(HERE / "templates"), autoescape=True)
    env.globals |= {"views": VIEWS, "reasons": REASON_LABELS, "statuses": STATUS_LABELS}
    # A browser may keep these files for days; a new address makes it fetch the new version.
    files = [HERE / "static" / name for name in ("page.js", "style.css")]
    env.globals["version"] = hashlib.sha256(b"".join(f.read_bytes() for f in files)).hexdigest()[:8]
    finder = Discovery(settings)
    worker = Worker(lambda: get_provider(settings))
    shown = {"last": ""}

    def render(name: str, status: int = 200, **context: Any) -> HTMLResponse:
        state = worker.state()
        if not state["running"]:  # a finished task is reported once
            if state["message"] == shown["last"]:
                state["message"] = ""
            shown["last"] = worker.message
        page = env.get_template(name).render(
            {"here": "/", "searching": finder.running, "ai_state": state} | context
        )
        return HTMLResponse(page, status_code=status)

    def home(request: Request) -> HTMLResponse:
        view = request.query_params.get("view", "today")
        view = view if view in VIEWS else "today"
        query = request.query_params.get("q", "").strip()
        digits = request.query_params.get("page", "1")
        page = max(1, int(digits)) if digits.isdecimal() and len(digits) < 6 else 1
        chosen_filter, remembered = _filters(request)
        with shortlist.open_session(settings) as session:
            everything, profile = shortlist.load_entries(settings, session)
            entries = [e for e in everything if chosen_filter.allows(e)]
            quality = tracker.shortlist_quality(session)
            drafted = applying.drafted(session)
            groups = Counter(_group(e) for e in entries)
            show = request.query_params.get("show", "")
            show = show if show in GROUPS else ""
            total = 0
            if view == "today":
                chosen = shortlist.today_list(entries, settings.shortlist.size)
                cards = [_card(e, i) for i, e in enumerate(chosen, 1)]
            elif view == "waiting":
                order = {"promising": 0, "to read": 1, "no description": 2}
                found = [e for e in entries if e.stage in order]
                found.sort(
                    key=lambda e: (
                        order[e.stage],
                        -e.read.points if e.read else 0,
                        -e.fit.score,
                        e.job.id,
                    )
                )
                total = len(found)
                cards = [_card(e) for e in found[(page - 1) * PER_PAGE : page * PER_PAGE]]
            elif view == "saved":
                cards = [_card(e) for e in entries if e.app and e.app.status == "saved"]
            elif view == "resumes":
                cards = [_card(e) for e in everything if e.job.id in drafted]
            elif view == "applied":
                hidden = ("saved", "not_interested")
                tracked = [e for e in entries if e.app and e.app.status not in hidden]
                tracked.sort(key=lambda e: (e.app.follow_up_on or date.max, e.job.id))
                cards = [_card(e) for e in tracked]
            else:
                wanted = set(tokens(query))
                found = [
                    e
                    for e in entries
                    if wanted <= set(tokens(f"{e.job.title} {e.job.company}"))
                    and show in ("", _group(e))
                ]
                order = list(GROUPS)
                found.sort(key=lambda e: (order.index(_group(e)), -e.fit.score, e.job.id))
                total = len(found)
                cards = [_card(e) for e in found[(page - 1) * PER_PAGE : page * PER_PAGE]]
            reply = render(
                "list.html",
                active=chosen_filter,
                places=place_choices([s for s in load_searches(settings) if s.active]),
                kinds=get_args(EmploymentType),
                hidden=len(everything) - len(entries),
                view=view,
                cards=cards,
                query=query,
                drafted=drafted,
                groups=[(k, *GROUPS[k], groups[k]) for k in GROUPS if groups[k]],
                show=show,
                in_full=sum(e.review is not None for e in entries),
                page=page,
                pages=-(-total // PER_PAGE),
                total=total,
                message=request.query_params.get("message") or finder.message,
                has_profile=profile is not None,
                has_search=any(s.active for s in load_searches(settings)),
                progress=Counter(e.stage for e in entries),
                full_reviews=settings.shortlist.full_reviews,
                waiting={
                    "read": len(shortlist.to_read(entries)),
                    "review": len(shortlist.to_review(entries, settings.shortlist.full_reviews)),
                },
                worth=sum(e.for_today for e in entries),
                stored=len(everything),
                last_search=_last_search(settings),
                daily_problem=runs.failing(settings),
                due=sum(_card(e)["due"] for e in everything if e.app),
                quality=quality,
            )
        if "f" in request.query_params:
            reply.set_cookie(COOKIE, remembered, 90 * 86400, httponly=True, samesite="strict")
        return reply

    def detail(request: Request) -> HTMLResponse:
        with shortlist.open_session(settings) as session:
            entries, _ = shortlist.load_entries(settings, session)
            job_id = request.path_params["job_id"]
            entry = next((e for e in entries if e.job.id == job_id), None)
            if entry is None:
                return render("error.html", 404, text="That job is no longer stored.")
            return render(
                "job.html",
                view="",
                here=f"/job/{job_id}",
                c=_card(entry),
                drafted=applying.drafted(session),
                description=plain_text(entry.job.description or ""),
                message=request.query_params.get("message", ""),
            )

    def application(request: Request) -> HTMLResponse:
        found = applying.view(settings, request.path_params["job_id"])
        if found is None:
            return render("error.html", 404, text="There is no application draft for this job.")
        message = request.query_params.get("message", "")
        return render("application.html", view="", a=found, message=message, here=request.url.path)

    async def remake(request: Request) -> RedirectResponse:
        return await run_in_threadpool(_remake, request, await request.form())

    def _remake(request: Request, form: Any) -> RedirectResponse:
        job_id = request.path_params["job_id"]
        originals = set(map(str, form.getlist("line"))) - set(map(str, form.getlist("use")))
        letter, message = str(form.get("letter", ""))[:8000], str(form.get("message", ""))[:2000]
        try:
            applying.remake(settings, job_id, originals, letter, message)
            text = "Your files are ready."
        except applying.ApplyError as exc:
            text = str(exc)
        return back(request, {"next": f"/job/{job_id}/application"}, text)

    def file(request: Request) -> Any:
        wanted = request.path_params
        found = applying.made_file(settings, wanted["job_id"], wanted["name"])
        if found is None:
            return render("error.html", 404, text="That file does not exist.")
        return FileResponse(found, filename=found.name)

    def preview(request: Request) -> Response:
        """The finished PDF as a picture, so the user sees exactly what an employer gets."""
        found = applying.made_file(settings, request.path_params["job_id"], "resume.pdf")
        image = page_image(found, request.path_params["page"]) if found else None
        if image is None:
            return PlainTextResponse("Not found", 404)
        return Response(image, media_type="image/png", headers={"cache-control": "no-store"})

    def back(request: Request, form: Any, message: str = "") -> RedirectResponse:
        target = str(form.get("next") or "/")
        if not target.startswith("/") or target.startswith(("//", "/\\")):
            target = "/"
        if message:
            joiner = "&" if "?" in target else "?"
            target += joiner + urlencode({"message": message})
        return RedirectResponse(target, status_code=303)

    async def decide(request: Request) -> RedirectResponse:
        form = await request.form()
        return await run_in_threadpool(_decide, request, form)

    def _decide(request: Request, form: Any) -> RedirectResponse:
        job_id, action = request.path_params["job_id"], str(form.get("status", ""))
        days = settings.shortlist.follow_up_days
        rank = str(form.get("rank") or "")
        with shortlist.open_session(settings) as session:
            try:
                if action == "undo":
                    tracker.clear(session, job_id)
                    return back(request, form, "Undone.")
                if action == "followed_up":
                    tracker.followed_up(session, job_id, days)
                    return back(request, form, f"Noted. You'll be reminded again in {days} days.")
                note = form.get("note")
                tracker.set_status(
                    session,
                    job_id,
                    action,
                    reason=str(form.get("reason") or "") or None,
                    note=str(note)[:2000] if note is not None else None,
                    follow_up_days=days,
                    shown_rank=int(rank) if rank.isdecimal() and len(rank) < 4 else None,
                )
            except tracker.TrackerError as exc:
                return back(request, form, str(exc))
        return back(request, form, f"Moved to {STATUS_LABELS[action].lower()}.")

    async def check(request: Request) -> RedirectResponse:
        form = await request.form()
        outcome = await run_in_threadpool(check_open, settings, request.path_params["job_id"])
        text = {
            "open": "Still open: the advert is up.",
            "closed": "This job has closed.",
            "unknown": "The site gave no clear answer. Open the advert to check.",
        }[outcome]
        return back(request, form, text)

    async def search_now(request: Request) -> RedirectResponse:
        form = await request.form()
        return back(request, form, await run_in_threadpool(finder.start))

    def status(request: Request) -> JSONResponse:
        return JSONResponse({"running": finder.running, "message": finder.message})

    def config_problem(request: Request, exc: Exception) -> HTMLResponse:
        return render("error.html", 500, text=str(exc))

    app = Starlette(
        routes=[
            Route("/", home),
            Route("/job/{job_id:int}", detail),
            Route("/job/{job_id:int}/status", decide, methods=["POST"]),
            Route("/job/{job_id:int}/check", check, methods=["POST"]),
            Route("/job/{job_id:int}/application", application),
            Route("/job/{job_id:int}/application", remake, methods=["POST"]),
            Route("/job/{job_id:int}/file/{name}", file),
            Route("/job/{job_id:int}/preview/{page:int}", preview),
            Route("/search", search_now, methods=["POST"]),
            Route("/search/status", status),
            *work.routes(settings, worker, render, back),
            Mount("/static", StaticFiles(directory=HERE / "static")),
        ],
        middleware=[
            Middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"]),
            Middleware(SameSite),
        ],
        exception_handlers={SearchError: config_problem, ProfileError: config_problem},
    )
    return app


STATUS_LABELS = {
    "saved": "Saved", "applied": "Applied", "interviewing": "Interviewing", "offer": "Offer",
    "rejected": "Rejected", "withdrawn": "Withdrawn", "not_interested": "Not for me",
}  # fmt: skip
REASON_LABELS = {
    "role": "Wrong kind of work", "level": "Wrong level", "company": "Not this company",
    "location": "Location", "pay": "Pay", "closed": "Already closed", "other": "Other",
}  # fmt: skip


class SameSite:
    """Refuse changes sent from another website, and add protective headers."""

    def __init__(self, app: Any):
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}
        origin = headers.get("origin")
        foreign = origin is not None and urlsplit(origin).netloc != headers.get("host")
        foreign = foreign or headers.get("sec-fetch-site") in ("cross-site", "same-site")
        if scope["method"] not in ("GET", "HEAD") and foreign:
            return await PlainTextResponse("Refused", 403)(scope, receive, send)

        async def send_secured(message: Any) -> None:
            if message["type"] == "http.response.start":
                message["headers"] = [
                    *message["headers"],
                    (b"content-security-policy", _CSP.encode()),
                    (b"cache-control", b"no-cache"),
                    (b"x-content-type-options", b"nosniff"),
                    (b"referrer-policy", b"same-origin"),
                ]
            await send(message)

        await self.app(scope, receive, send_secured)


def _refresh(settings: Settings) -> None:
    try:
        shortlist.refresh(settings)
    except Exception:
        log.exception("could not update text similarity")


def serve(settings: Settings, port: int, browser: bool = True) -> None:
    url = f"http://127.0.0.1:{port}/"
    with socket.socket() as probe:
        taken = probe.connect_ex(("127.0.0.1", port)) == 0
    if taken:
        print(f"Port {port} is in use. If getajob is already open, go to {url}")
        print("Otherwise choose another port: getajob open --port 8766")
        if browser:
            webbrowser.open(url)
        return
    threading.Thread(target=_refresh, args=(settings,), daemon=True).start()
    if browser:
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    print(f"Your shortlist is at {url}  (Ctrl+C to stop)")
    uvicorn.run(create_app(settings), host="127.0.0.1", port=port, log_level="warning")
