"""Fetch a missing description from a posting's own page.

Most job pages embed schema.org JobPosting data. LinkedIn's public pages do not, so its
description element is read instead.
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass
from datetime import date
from typing import Any

import httpx
import lxml.html

from getajob.adapters.base import html_to_text

_LINKEDIN_CLASS = "show-more-less-html__markup"


@dataclass
class Detail:
    description: str | None = None
    error: str | None = None
    blocked: bool = False
    closed: bool = False  # the page is gone or says the deadline has passed


def _find_posting(node: Any) -> dict[str, Any] | None:
    if isinstance(node, dict):
        kind = node.get("@type")
        if "JobPosting" in (kind if isinstance(kind, list) else [kind]):
            return node
        node = list(node.values())
    if isinstance(node, list):
        return next((hit for child in node if (hit := _find_posting(child))), None)
    return None


def _structured(page: str) -> dict[str, Any] | None:
    pattern = r"<script[^>]+application/ld\+json[^>]*>(.*?)</script>"
    for block in re.findall(pattern, page, flags=re.S | re.I):
        try:
            posting = _find_posting(json.loads(block))
        except ValueError:
            continue
        if posting:
            return posting
    return None


def parse_posting(page: str) -> str | None:
    posting = _structured(page)
    if posting and posting.get("description"):
        # Usually HTML that has been escaped once more for embedding.
        return html_to_text(html.unescape(posting["description"])) or None
    return _linkedin_description(page)


def _expired(page: str) -> bool:
    until = str((_structured(page) or {}).get("validThrough") or "")[:10]
    try:
        return date.fromisoformat(until) < date.today()
    except ValueError:
        return False


def _linkedin_description(page: str) -> str | None:
    if _LINKEDIN_CLASS not in page:
        return None
    found = lxml.html.fromstring(page).find_class(_LINKEDIN_CLASS)
    markup = lxml.html.tostring(found[0], encoding="unicode", with_tail=False) if found else ""
    return html_to_text(markup) or None


def fetch_detail(url: str, proxy: str | None = None) -> Detail:
    if proxy == "localhost":
        proxy = None
    elif proxy and "://" not in proxy:
        proxy = f"http://{proxy}"
    headers = {"User-Agent": "Mozilla/5.0", "Accept-Language": "en"}
    try:
        with httpx.Client(proxy=proxy, headers=headers, timeout=20, follow_redirects=True) as c:
            response = c.get(url)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        return Detail(error=type(exc).__name__)  # the message could contain proxy credentials
    if response.status_code != 200:
        blocked = response.status_code in (403, 429, 999)  # 999 is LinkedIn's refusal
        closed = response.status_code in (404, 410)
        return Detail(error=f"HTTP {response.status_code}", blocked=blocked, closed=closed)
    description = parse_posting(response.text)
    error = None if description else "no description on the page"
    return Detail(description, error, closed=_expired(response.text))
