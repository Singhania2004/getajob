"""Entry points shared by the MCP server and the CLI."""

from __future__ import annotations

from typing import Any

from getajob.config import Settings
from getajob.core import shortlist
from getajob.core.db import make_engine, make_session_factory
from getajob.core.jobs import discovery, listing, runs
from getajob.core.search.schema import JobSearch
from getajob.core.search.store import SearchError, load_searches


def _find(settings: Settings, search_id: str) -> JobSearch:
    searches = {s.id: s for s in load_searches(settings)}
    if search_id not in searches:
        raise SearchError(f"No search with id {search_id!r}. Existing: {list(searches)}.")
    return searches[search_id]


def discover(
    settings: Settings, search_id: str | None = None, sources: list[str] | None = None
) -> dict[str, Any]:
    """Run one search, or every active one. Raises ``SearchBusy`` if one is running already."""
    if search_id:
        searches = [_find(settings, search_id)]
    else:
        searches = [s for s in load_searches(settings) if s.active]
    if not searches:
        raise SearchError("No active searches. Describe the job you want first (save_search).")
    with runs.only_search(settings):
        try:
            report = _discover(settings, searches, sources)
        except Exception as exc:
            runs.record(settings, None, f"The search failed: {type(exc).__name__}.")
            raise
        runs.record(settings, report)
    return report


def _discover(
    settings: Settings, searches: list[JobSearch], sources: list[str] | None
) -> dict[str, Any]:
    report = discovery.discover(settings, searches, sources)
    shortlist.refresh(settings)
    today = shortlist.get_shortlist(settings)
    report["still_open"] = discovery.recheck(settings, [j["id"] for j in today["jobs"]])
    report["progress"] = shortlist.get_shortlist(settings)["progress"]
    return report


def fetch_descriptions(settings: Settings) -> dict[str, Any]:
    """Fill in missing adverts, the most wanted places first."""
    fetched = discovery.fetch_descriptions(
        settings, [s for s in load_searches(settings) if s.active]
    )
    shortlist.refresh(settings)
    return {"descriptions": fetched, "progress": shortlist.get_shortlist(settings)["progress"]}


def list_jobs(settings: Settings, search_id: str | None = None, **filters: Any) -> dict[str, Any]:
    search = _find(settings, search_id) if search_id else None
    engine = make_engine(settings)
    try:
        with make_session_factory(engine)() as session:
            return listing.list_jobs(session, search, **filters)
    finally:
        engine.dispose()


def get_job(settings: Settings, job_id: int) -> dict[str, Any] | None:
    found = discovery.get_job(settings, job_id)
    if found is None:
        return None
    job, postings = found
    closed = all(p.closed_at for p in postings)
    apply_urls = {p.source: p.apply_url for p in postings if p.apply_url and not p.closed_at}
    return {
        **listing.summary(job),
        "status": "closed" if closed else "open",
        "apply_urls": apply_urls,
        "description": job.description or "(not available; open the posting's URL)",
    }
