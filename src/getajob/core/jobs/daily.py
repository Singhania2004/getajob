"""The search the computer starts by itself once a day. It never uses the AI."""

from __future__ import annotations

import logging
import socket
import time
from collections.abc import Callable

from getajob.config import Settings
from getajob.core import shortlist
from getajob.core.jobs import runs, service
from getajob.core.jobs.models import utcnow
from getajob.core.search.store import SearchError

log = logging.getLogger("getajob.daily")

# Nobody is waiting, so there is time for sites that must be asked slowly. With the descriptions
# and the check for closed jobs, which get two thirds each, this makes about 15 minutes.
SEARCH_SECONDS = 400
WAIT_FOR_NETWORK = 3 * 3600


def _online() -> bool:
    try:
        socket.getaddrinfo("www.linkedin.com", 443)
    except OSError:
        return False
    return True


def _wait_for_network() -> bool:
    """After sleep the connection takes a while, or the user is still on the way."""
    deadline = time.monotonic() + WAIT_FOR_NETWORK
    while not _online():
        if time.monotonic() > deadline:
            return False
        time.sleep(60)
    return True


def run(settings: Settings, notify: Callable[[str], None]) -> str:
    """Search, and tell the user if there is something to read. Returns what happened."""
    if not _wait_for_network():
        runs.record(settings, None, "There was no internet connection.")
        return "No internet connection."
    if runs.searched_lately(settings):
        return "Skipped: already searched within the last hour."
    longer = settings.discovery.model_copy(
        update={"max_seconds": max(SEARCH_SECONDS, settings.discovery.max_seconds)}
    )
    started = utcnow().replace(tzinfo=None)
    try:
        report = service.discover(settings.model_copy(update={"discovery": longer}))
    except SearchError as exc:  # includes a search running already
        return f"Skipped: {exc}"
    with shortlist.open_session(settings) as session:
        entries, _ = shortlist.load_entries(settings, session)
        fresh = [e for e in entries if e.job.first_seen.replace(tzinfo=None) >= started]
        count = sum(e.stage in ("to read", "no description") for e in fresh)
    if count:
        jobs = "1 new job" if count == 1 else f"{count} new jobs"
        notify(f"{jobs} passed your filters. Open getajob to review them.")
    return f"Found {report['new_jobs']} new jobs, {count} of them passed the filters."
