"""Remote, hybrid or on-site: the board's own field, else a clearly labelled line in the advert."""

from __future__ import annotations

import re
from functools import lru_cache

from getajob.core.jobs.models import Job

_LABEL = re.compile(
    r"^\W*(?:work(?:ing|place)?|job|remote)\s*(?:mode|model|type|location|arrangement|status)"
    r"\W*[:\-–]\W*(.{2,90})",
    re.I | re.M,
)
_REMOTE = re.compile(r"\bremote|\bwork from home|\bwfh\b", re.I)
_OFFICE = re.compile(r"\bon-?\s?site|\bin-?\s?person|\boffice\b", re.I)
_NOT = re.compile(r"\b(?:no|not|non|without)\b", re.I)
_MAYBE = re.compile(
    r"\b(?:fully remote|remote[- ](?:role|job|position|work|working|option|opportunit|"
    r"location|friendly|first|setup|team)\w*|(?:be|or|open to) remote|work from home|wfh)\b"
    r"|/ ?remote\b",
    re.I,
)
_AROUND = 60  # characters of context to quote


@lru_cache(maxsize=4096)
def _from_text(text: str) -> str | None:
    for match in _LABEL.finditer(text):
        value = match[1]
        remote, office = _REMOTE.search(value), _OFFICE.search(value)
        if _NOT.search(value):
            continue
        if re.search(r"\bhybrid\b", value, re.I) or (remote and office):
            return "hybrid"
        if remote or office:
            return "remote" if remote else "onsite"
    return None


def work_mode(job: Job) -> str | None:
    return job.work_mode or _from_text(job.description or "")


@lru_cache(maxsize=4096)
def _mention(text: str) -> str | None:
    for match in _MAYBE.finditer(text):
        before = re.split(r"[.\n]", text[max(0, match.start() - _AROUND) : match.start()])[-1]
        after = re.split(r"[.\n]", text[match.end() : match.end() + _AROUND])[0]
        quote = before + match[0] + after
        if not _NOT.search(quote):
            return " ".join(quote.split())
    return None


def maybe_remote(job: Job) -> str | None:
    """A looser mention of remote work, to show rather than rely on."""
    return None if work_mode(job) else _mention(job.description or "")
