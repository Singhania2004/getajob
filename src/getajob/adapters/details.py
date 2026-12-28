"""Fetch a missing description from a posting's own page.

Most job pages embed schema.org JobPosting data. LinkedIn's public pages do not, so its
description element is read instead.
"""

from __future__ import annotations

import html
import ipaddress
import json
import re
import socket
from dataclasses import dataclass
from datetime import date
from typing import Any

import httpx
import lxml.html

from getajob.adapters.base import html_to_text

_LINKEDIN_CLASS = "show-more-less-html__markup"
_CLOSED = re.compile(
    r"no longer accepting applications"
    r"|\b(?:job|position|posting|vacancy|role|requisition|opening|opportunity)\s+"
    r"(?:(?:is|has)\s+(?:now\s+)?(?:no longer (?:available|open|active|accepting)|closed|expired|"
    r"been (?:filled|closed|removed)))",
    re.I,
)
_HYPOTHETICAL = re.compile(r"\b(?:if|once|until|when|after|unless|before)\b", re.I)


@dataclass
class Detail:
    description: str | None = None
    error: str | None = None
    blocked: bool = False
    closed: bool = False  # the page is gone, or says the job is
    page_title: str = ""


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


def _says_closed(tree: Any) -> bool:
    """Visible text only: scripts carry such messages for every job."""
    for hidden in tree.xpath("//script|//style|//noscript|//template"):
        hidden.drop_tree()
    text = " ".join(tree.text_content().split())
    return any(
        not _HYPOTHETICAL.search(text[max(0, m.start() - 40) : m.start()])
        for m in _CLOSED.finditer(text)
    )


def _public_only(request: httpx.Request) -> None:
    """Adverts supply these links, so never follow one into the user's own network."""
    try:
        found = socket.getaddrinfo(request.url.host, None)
    except OSError:
        return  # the request itself will fail
    if not all(ipaddress.ip_address(a[4][0].split("%")[0]).is_global for a in found):
        raise httpx.UnsupportedProtocol("not a public address")


def _linkedin_description(page: str) -> str | None:
    if _LINKEDIN_CLASS not in page:
        return None
    found = lxml.html.fromstring(page).find_class(_LINKEDIN_CLASS)
    markup = lxml.html.tostring(found[0], encoding="unicode", with_tail=False) if found else ""
    return html_to_text(markup) or None


def fetch_detail(url: str, proxy: str | None = None, public_only: bool = False) -> Detail:
    """``public_only`` is for links taken from adverts rather than built by a job board."""
    if proxy == "localhost":
        proxy = None
    elif proxy and "://" not in proxy:
        proxy = f"http://{proxy}"
    headers = {"User-Agent": "Mozilla/5.0", "Accept-Language": "en"}
    try:
        hooks = {"request": [_public_only]} if public_only else {}
        with httpx.Client(
            proxy=proxy, headers=headers, timeout=20, follow_redirects=True, event_hooks=hooks
        ) as c:
            response = c.get(url)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        return Detail(error=type(exc).__name__)  # the message could contain proxy credentials
    if response.status_code != 200:
        blocked = response.status_code in (401, 403, 429, 999)  # 999 is LinkedIn's refusal
        closed = response.status_code in (404, 410)
        return Detail(error=f"HTTP {response.status_code}", blocked=blocked, closed=closed)
    description = parse_posting(response.text)
    error = None if description else "no description on the page"
    closed, title = _expired(response.text), ""
    if response.text.strip():
        try:
            tree = lxml.html.fromstring(response.content)
            title = " ".join((tree.findtext(".//title") or "").split())
            closed = closed or _says_closed(tree)
        except (lxml.etree.LxmlError, ValueError):
            pass
    return Detail(description, error, closed=closed, page_title=title)


def _naukri_reply(external_id: str, proxy: str | None) -> tuple[int, Any]:
    """Naukri's job pages are empty without a browser, so read them the way JobSpy does."""
    from jobspy.naukri.constant import job_page_headers
    from jobspy.naukri.util import generate_nkparam
    from jobspy.util import TLSRotating

    job_id = external_id.removeprefix("nk-")
    session = TLSRotating([proxy] if proxy else None)
    try:
        reply = session.get(
            f"https://www.naukri.com/jobapi/v4/job/{job_id}",
            headers=job_page_headers | {"nkparam": generate_nkparam(job_id)},
            timeout=20,
        )
        return reply.status_code, reply.json()
    finally:
        session.close()


def naukri_detail(external_id: str, proxy: str | None = None) -> Detail:
    try:
        status, data = _naukri_reply(external_id, proxy)
    except Exception as exc:  # JobSpy's internals may change; that must not end a run
        return Detail(error=type(exc).__name__)
    data = data if isinstance(data, dict) else {}
    if status in (403, 406, 429):  # 406 asks for a captcha
        return Detail(error=f"HTTP {status}", blocked=True)
    if str((data.get("metaSearch") or {}).get("isExpiredJob")) == "1":
        return Detail(error="expired", closed=True)
    text = html_to_text((data.get("jobDetails") or {}).get("description") or "")
    return Detail(text or None, None if text else f"no description (HTTP {status})")
