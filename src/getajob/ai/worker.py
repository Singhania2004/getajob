"""One AI task at a time, in the background, so that the page stays usable."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any

from getajob.ai.provider import AIError, Provider, Stopped
from getajob.ai.steps import Run
from getajob.core.apply.service import ApplyError
from getajob.core.profile.ingest import IngestError
from getajob.core.profile.store import ProfileError
from getajob.core.search.store import SearchError

log = logging.getLogger("getajob.ai")
_EXPECTED = (AIError, ApplyError, IngestError, ProfileError, SearchError)


class Worker:
    def __init__(self, provider: Callable[[], Provider]):
        self.provider, self.lock = provider, threading.Lock()
        self.message, self.link, self.failed = "", "", False
        self.run: Run | None = None

    @property
    def running(self) -> bool:
        return self.lock.locked()

    def start(self, work: Callable[[Run], str], link: str) -> bool:
        """``link`` is where the result can be seen. False if something is still running."""
        if not self.lock.acquire(blocking=False):
            return False
        self.message, self.link, self.failed = "Starting.", link, False
        try:
            self.run = Run(self.provider(), self._say)
            threading.Thread(target=self._work, args=(work,), daemon=True).start()
        except Exception:
            self.lock.release()
            raise
        return True

    def stop(self) -> None:
        if self.running and self.run:
            self.message = "Stopping."
            self.run.stop.set()

    def state(self) -> dict[str, Any]:
        return {
            "running": self.running, "message": self.message, "link": self.link,
            "failed": self.failed,
        }  # fmt: skip

    def _say(self, text: str) -> None:
        self.message = text

    def _work(self, work: Callable[[Run], str]) -> None:
        run = self.run
        try:
            text = work(run)
        except Stopped:
            text = "Stopped. What was finished is saved."
        except _EXPECTED as exc:
            text, self.failed = str(exc), True
        except Exception:
            log.exception("AI task failed")
            text, self.failed = "Something went wrong. Details are in data/logs.", True
        finally:
            used = f" (about {round(run.tokens, -3) // 1000}k tokens)" if run.tokens > 999 else ""
            log.info("AI task ended, %d tokens", run.tokens)
            self.message = text + used
            self.lock.release()
