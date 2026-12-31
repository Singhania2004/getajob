"""One search at a time on this computer, and a record of how the last one went."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, BinaryIO

from sqlalchemy import func, select

from getajob.config import Settings
from getajob.core.db import AppMeta, make_engine, make_session_factory
from getajob.core.jobs.models import SourceRun
from getajob.core.search.store import SearchError

SEARCH_GAP = timedelta(hours=1)  # keeps repeated searches from hammering the job boards
FAILING_AFTER = timedelta(days=3)
_NAMES = {"linkedin": "LinkedIn", "smartrecruiters": "SmartRecruiters"}
_LAST, _DAILY = "last_search", "daily_since"


class SearchBusy(SearchError):
    """Another window, chat or the daily search is searching right now."""


def _lock(file: BinaryIO) -> None:
    """Fails if another process holds it. The system releases it even after a crash."""
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextmanager
def only_search(settings: Settings) -> Iterator[None]:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    with (settings.data_dir / "search.lock").open("ab") as file:
        file.seek(0)
        try:
            _lock(file)
        except OSError as exc:
            raise SearchBusy("A search is already running.") from exc
        yield  # closing the file releases it


def is_running(settings: Settings) -> bool:
    try:
        with only_search(settings):
            return False
    except SearchBusy:
        return True


def _get(settings: Settings, key: str) -> str | None:
    engine = make_engine(settings)
    try:
        with make_session_factory(engine)() as session:
            row = session.get(AppMeta, key)
            return row.value if row else None
    finally:
        engine.dispose()


def _put(settings: Settings, key: str, value: str | None) -> None:
    engine = make_engine(settings)
    try:
        with make_session_factory(engine)() as session:
            if value is not None:
                session.merge(AppMeta(key=key, value=value))
            elif row := session.get(AppMeta, key):
                session.delete(row)
            session.commit()
    finally:
        engine.dispose()


def searched_lately(settings: Settings) -> bool:
    engine = make_engine(settings)
    try:
        with make_session_factory(engine)() as session:
            last = session.scalar(select(func.max(SourceRun.finished_at)))
    finally:
        engine.dispose()
    return bool(last and datetime.now(UTC) - last.replace(tzinfo=UTC) < SEARCH_GAP)


def _refused(sources: dict[str, dict[str, Any]]) -> list[str]:
    """Names a person knows: 'LinkedIn', or the employer whose own site it was."""
    names = []
    for source, row in sources.items():
        if row.get("blocked") or row.get("cooling_down_until"):
            error = (row.get("errors") or [""])[-1]
            employer = error.partition(": HTTP")[0] if ": HTTP" in error else ""
            names.append(
                employer or source.partition(":")[2] or _NAMES.get(source, source.capitalize())
            )
    return sorted(set(names))


def record(settings: Settings, report: dict[str, Any] | None, problem: str = "") -> None:
    """``report`` is None if the search could not run at all."""
    old = last(settings) or {}
    now = datetime.now(UTC).isoformat(timespec="seconds")
    sources = (report or {}).get("sources", {})
    ok = any(r["queries"] > len(r.get("errors", [])) for r in sources.values())
    if report and not ok:
        errors = [e for r in sources.values() for e in r.get("errors", [])]
        problem = errors[0] if errors else "No site could be asked."
    refused = _refused(sources)
    data = {
        "at": now,
        "ok_at": now if ok else old.get("ok_at"),
        "new": (report or {}).get("new_jobs", 0),
        "refused": refused[:5],
        "refused_more": max(0, len(refused) - 5),
        "problem": "" if ok else problem[:200],
    }
    _put(settings, _LAST, json.dumps(data))


def last(settings: Settings) -> dict[str, Any] | None:
    value = _get(settings, _LAST)
    return json.loads(value) if value else None


def set_daily(settings: Settings, on: bool) -> None:
    _put(settings, _DAILY, datetime.now(UTC).isoformat(timespec="seconds") if on else None)


def failing(settings: Settings) -> str | None:
    """Why the daily search has brought nothing for days; None if all is well or it is off."""
    since = _get(settings, _DAILY)
    if not since:
        return None
    run = last(settings) or {}
    good = max(datetime.fromisoformat(t) for t in (since, run.get("ok_at")) if t)
    if datetime.now(UTC) - good < FAILING_AFTER:
        return None
    return run.get("problem") or "Windows did not start it. Turn it off and on again."
