"""Turn the resume, GitHub account and portfolio into plain text.

The extracted text is stored under ``<data_dir>/sources`` and is exactly what the tools
return, so evidence quoted from a tool result can be verified against the stored copy.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import docx
import httpx
import pymupdf
import trafilatura

from getajob.config import Settings

log = logging.getLogger("getajob.ingest")

SOURCES = ("resume", "github", "portfolio")
GITHUB_API = "https://api.github.com"
MAX_REPOS = 40  # unauthenticated GitHub allows 60 requests/hour; one per repo plus a few
MAX_README = 3000
MAX_PORTFOLIO = 30_000
_HEADERS = {"User-Agent": "getajob"}
_INVISIBLE = re.compile("[\u200b-\u200f\u2060\ufeff\u00ad]")


class IngestError(Exception):
    """A source could not be read; the message is meant for the user."""


# --- storage ---------------------------------------------------------------------------


def _store(settings: Settings, name: str, origin: str, text: str) -> dict[str, Any]:
    settings.sources_dir.mkdir(parents=True, exist_ok=True)
    (settings.sources_dir / f"{name}.txt").write_text(text, encoding="utf-8")
    log.info("Ingested %s (%d chars)", name, len(text))
    return {
        "source": name,
        "origin": origin,
        "ingested_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "chars": len(text),
        "text": text,
    }


def load_sources(settings: Settings) -> dict[str, str]:
    paths = {name: settings.sources_dir / f"{name}.txt" for name in SOURCES}
    return {n: p.read_text(encoding="utf-8") for n, p in paths.items() if p.is_file()}


# --- resume ----------------------------------------------------------------------------


def _tidy(text: str) -> str:
    lines = (re.sub(r"[ \t\xa0]+", " ", x).strip() for x in _INVISIBLE.sub("", text).splitlines())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _pdf_text(path: Path) -> tuple[str, list[str]]:
    # No sort=True: position sorting drops the i/l of fi/fl ligatures ("refnement").
    with pymupdf.open(path) as doc:
        if doc.needs_pass:
            raise IngestError(f"{path.name} is password-protected.")
        text = "\n".join(page.get_text() for page in doc)
        links = [link["uri"] for page in doc for link in page.get_links() if link.get("uri")]
    return text, links


def _docx_text(path: Path) -> tuple[str, list[str]]:
    document = docx.Document(str(path))
    lines: list[str] = []
    for block in document.iter_inner_content():  # paragraphs and tables in document order
        if isinstance(block, docx.table.Table):
            lines += [" | ".join(c.text.strip() for c in row.cells) for row in block.rows]
        else:
            lines.append(block.text)
    links = [r.target_ref for r in document.part.rels.values() if r.reltype.endswith("/hyperlink")]
    return "\n".join(lines), links


def find_resume(settings: Settings) -> Path:
    folder = settings.resume_dir
    found = [p for ext in ("*.pdf", "*.docx") for p in folder.glob(ext) if p.name[:2] != "~$"]
    if not found:
        raise IngestError(f"No PDF or DOCX resume found in {folder}.")
    return max(found, key=lambda p: p.stat().st_mtime)


def ingest_resume(settings: Settings, path: str | None = None) -> dict[str, Any]:
    file = Path(path).expanduser() if path else find_resume(settings)
    readers = {".pdf": _pdf_text, ".docx": _docx_text}
    reader = readers.get(file.suffix.lower())
    if reader is None:
        raise IngestError(f"Unsupported resume type {file.suffix!r}: use PDF or DOCX.")
    if not file.is_file():
        raise IngestError(f"Resume not found: {file}")
    try:
        raw, links = reader(file)
    except IngestError:
        raise
    except Exception as exc:  # parsers raise many types on corrupt files
        raise IngestError(f"Could not read {file.name}: {exc}") from exc
    text = _tidy(raw)
    if len(text) < 100:
        raise IngestError(f"{file.name} has almost no text. If it is a scan, export a text PDF.")
    if links:
        text += "\n\nLinks:\n" + "\n".join(dict.fromkeys(links))
    return _store(settings, "resume", str(file), text)


# --- GitHub ----------------------------------------------------------------------------


def _clean_readme(markdown: str) -> str:
    text = re.sub(r"<!--.*?-->", "", markdown, flags=re.S)
    text = re.sub(r"\[!\[([^\]]*)\]\([^)]*\)\]\([^)]*\)", r"\1", text)  # badges: keep the label
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    text = _tidy(re.sub(r"</?[a-zA-Z][^>]*>", "", text))
    return text if len(text) <= MAX_README else text[:MAX_README].rstrip() + "\n[truncated]"


def _github_get(client: httpx.Client, path: str, **kwargs: Any) -> httpx.Response | None:
    response = client.get(GITHUB_API + path, **kwargs)
    if response.status_code == 404:
        return None
    if response.status_code in (403, 429):
        raise IngestError(
            "GitHub rate limit reached (60 requests/hour without a token). "
            "Wait an hour or set the GITHUB_TOKEN environment variable."
        )
    if response.status_code == 401:
        raise IngestError("GitHub rejected GITHUB_TOKEN.")
    response.raise_for_status()
    return response


def _username(value: str) -> str:
    name = re.sub(r"^(https?://)?(www\.)?github\.com/", "", value.strip()).strip("/@")
    if not re.fullmatch(r"[A-Za-z0-9-]{1,39}", name):
        raise IngestError(f"Not a GitHub username or profile URL: {value!r}")
    return name


def ingest_github(settings: Settings, username: str | None = None) -> dict[str, Any]:
    value = username or settings.github_username
    if not value:
        raise IngestError("No GitHub username given; set profile.github_username in config.toml.")
    user = _username(value)
    headers = {**_HEADERS, "Accept": "application/vnd.github+json"}
    if token := os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    try:
        with httpx.Client(headers=headers, timeout=20, follow_redirects=True) as client:
            listing = _github_get(
                client, f"/users/{user}/repos", params={"per_page": 100, "sort": "pushed"}
            )
            if listing is None:
                raise IngestError(f"GitHub user {user!r} not found.")
            repos = [r for r in listing.json() if not r["fork"]]
            sections = [f"GitHub user: {user}\nhttps://github.com/{user}"]
            for repo in repos[:MAX_REPOS]:
                readme = _github_get(
                    client,
                    f"/repos/{repo['full_name']}/readme",
                    headers={"Accept": "application/vnd.github.raw+json"},
                )
                sections.append(_repo_section(repo, _clean_readme(readme.text) if readme else ""))
    except httpx.HTTPError as exc:
        raise IngestError(f"GitHub request failed: {exc}") from exc
    if len(repos) > MAX_REPOS:
        sections.append(f"[{len(repos) - MAX_REPOS} older repositories not read]")
    return _store(settings, "github", f"https://github.com/{user}", "\n\n".join(sections))


def _repo_section(repo: dict[str, Any], readme: str) -> str:
    fields = {
        "Description": repo.get("description"),
        "Main language": repo.get("language"),
        "Topics": ", ".join(repo.get("topics") or []),
        "Homepage": repo.get("homepage"),
        "Created": (repo.get("created_at") or "")[:10],
        "Last push": (repo.get("pushed_at") or "")[:10],
    }
    lines = [f"=== Repository: {repo['name']}", repo["html_url"]]
    lines += [f"{k}: {v}" for k, v in fields.items() if v]
    return "\n".join([*lines, "README:", readme or "(none)"])


# --- portfolio -------------------------------------------------------------------------


def _script_data(page: str) -> list[str]:
    """Content that only exists as data in inline scripts (JSON blocks, arrays of objects)."""
    found = []
    for attrs, body in re.findall(r"<script\b([^>]*)>(.*?)</script>", page, flags=re.S | re.I):
        if re.search(r"type\s*=\s*[\"']?application/(ld\+)?json", attrs):
            try:
                found.append(json.dumps(json.loads(body), ensure_ascii=False, indent=1))
            except ValueError:
                continue
        else:
            for match in re.finditer(r"=\s*(?=\[\s*\{)", body):
                found.append(_balanced(body, match.end()))
    return [f for f in found if f]


def _balanced(code: str, start: int) -> str:
    """The bracketed literal starting at ``start``, ignoring brackets inside strings."""
    depth, quote, i = 0, None, start
    while i < len(code):
        char = code[i]
        if quote:
            if char == "\\":
                i += 1
            elif char == quote:
                quote = None
        elif char in "\"'`":
            quote = char
        elif char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
            if depth == 0:
                return code[start : i + 1]
        i += 1
    return ""


def ingest_portfolio(settings: Settings, url: str | None = None) -> dict[str, Any]:
    url = url or settings.portfolio_url
    if not url:
        raise IngestError("No portfolio URL given; set profile.portfolio_url in config.toml.")
    if not re.match(r"https?://", url):
        raise IngestError(f"Portfolio URL must start with http:// or https://: {url!r}")
    try:
        response = httpx.get(url, headers=_HEADERS, timeout=20, follow_redirects=True)
        response.raise_for_status()
    except httpx.HTTPError as exc:
        raise IngestError(f"Could not fetch {url}: {exc}") from exc
    page = response.text
    # Tags laid out by CSS (<span>A</span><span>B</span>) would otherwise be joined into "AB".
    spaced = re.sub(r"(</(?:span|a|li|div|button|td)>)(?=<)", r"\1 ", page)
    text = trafilatura.extract(spaced, include_links=True, favor_recall=True) or ""
    if data := _script_data(page):
        text += "\n\nData embedded in page scripts:\n" + "\n\n".join(data)
    text = _tidy(text)
    if len(text) < 100:
        raise IngestError(f"{url} has almost no readable text; it may be rendered by JavaScript.")
    return _store(settings, "portfolio", url, text[:MAX_PORTFOLIO])
