"""Saved searches live in ``searches.yaml``, which the user may edit by hand."""

from __future__ import annotations

from typing import Any

import yaml
from pydantic import ValidationError

from getajob.config import Settings
from getajob.core.files import format_errors, write_yaml
from getajob.core.profile.ids import slugify
from getajob.core.search.questions import review
from getajob.core.search.schema import JobSearch

_HEADER = """\
# Your saved job searches. Edit freely; set `active: false` to pause one.
# The file is rewritten when a search is saved, so comments you add are not kept.
"""


class SearchError(Exception):
    """The searches could not be read or changed; the message says how to fix it."""


def dump_search(search: JobSearch) -> dict[str, Any]:
    return search.model_dump(mode="json", exclude_none=True)


def load_searches(settings: Settings) -> list[JobSearch]:
    path = settings.searches_path
    if not path.is_file():
        return []
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or []
        if not isinstance(data, list):
            raise SearchError(f"{path} must contain a list of searches.")
        searches = [JobSearch.model_validate(entry) for entry in data]
    except ValidationError as exc:
        raise SearchError(f"{path} is invalid: {format_errors(exc)}") from exc
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise SearchError(f"{path} is not valid YAML: {exc}") from exc
    for search in searches:
        search.id = search.id or slugify(search.name)
    ids = [s.id for s in searches]
    if dupes := sorted({i for i in ids if ids.count(i) > 1}):
        raise SearchError(f"{path} has several searches with the id or name {dupes}.")
    return searches


def _write(settings: Settings, searches: list[JobSearch]) -> None:
    write_yaml(settings.searches_path, _HEADER, [dump_search(s) for s in searches])


def save_search(settings: Settings, search: JobSearch) -> dict[str, Any]:
    """Create a search (no id) or replace an existing one (with its id)."""
    search = search.model_copy(deep=True)
    searches = load_searches(settings)
    ids = [s.id for s in searches]
    if search.id is None:
        search.id = slugify(search.name)
        if search.id in ids:
            raise SearchError(f"Search {search.id!r} exists: pass its id to update it, or rename.")
        searches.append(search)
    elif search.id in ids:
        searches[ids.index(search.id)] = search
    else:
        raise SearchError(f"No search with id {search.id!r}. Existing: {ids}. Omit id to create.")
    _write(settings, searches)
    return {"saved": True, "search": dump_search(search), "review": review(search)}


def delete_search(settings: Settings, search_id: str) -> None:
    searches = load_searches(settings)
    kept = [s for s in searches if s.id != search_id]
    if len(kept) == len(searches):
        raise SearchError(f"No search with id {search_id!r}.")
    _write(settings, kept)
