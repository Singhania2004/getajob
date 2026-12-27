"""Stable item IDs. Later phases cite these, so an ID must never change meaning."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Sequence

from getajob.core.profile.schema import Item, Profile


def slugify(text: str, max_len: int = 40) -> str:
    text = text.replace("+", " plus ").replace("#", " sharp ")
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return slug[:max_len].rstrip("-") or "item"


def _key(text: str) -> str:
    return " ".join(text.casefold().split())


_SECTIONS: list[tuple[str, str, Callable[..., str]]] = [
    ("skills", "skill", lambda i: i.name),
    ("experience", "exp", lambda i: f"{i.company} {i.title}"),
    ("projects", "proj", lambda i: i.name),
    ("education", "edu", lambda i: i.institution),
    ("achievements", "ach", lambda i: i.text),
]


def _assign(
    items: Sequence[Item],
    current: Sequence[Item],
    label: Callable[..., str],
    new_id: Callable[[Item], str],
    used: set[str],
) -> None:
    claimed = {i.id for i in items if i.id}
    by_key = {_key(label(c)): c.id for c in current if c.id not in claimed}
    for item in items:
        if item.id is None:
            # Same item sent back without its ID: keep the ID it already had.
            item.id = by_key.pop(_key(label(item)), None) or new_id(item)
        used.add(item.id)


def assign_ids(profile: Profile, current: Profile | None, used: set[str]) -> None:
    """Fill in missing IDs in place. ``used`` holds every ID ever issued; none is recycled."""
    used |= {i.id for i in profile.items() if i.id}

    def unique(base: str) -> str:
        candidate, n = base, 2
        while candidate in used:
            candidate, n = f"{base}-{n}", n + 1
        return candidate

    def next_bullet(parent_id: str) -> str:
        n = 1
        while f"{parent_id}-b{n}" in used:
            n += 1
        return f"{parent_id}-b{n}"

    for section, prefix, label in _SECTIONS:
        items = getattr(profile, section)
        old = getattr(current, section) if current else []
        _assign(
            items,
            old,
            label,
            lambda i, p=prefix, lb=label: unique(f"{p}-{slugify(lb(i))}"),
            used,
        )
        if section in ("experience", "projects"):
            old_by_id = {o.id: o for o in old}
            for parent in items:
                prev = old_by_id.get(parent.id)
                _assign(
                    parent.bullets,
                    prev.bullets if prev else [],
                    lambda b: b.text,
                    lambda _b, pid=parent.id: next_bullet(pid),
                    used,
                )


def duplicate_ids(profile: Profile) -> list[str]:
    seen: set[str] = set()
    dupes: list[str] = []
    for item in profile.items():
        if item.id and item.id in seen:
            dupes.append(item.id)
        elif item.id:
            seen.add(item.id)
    return dupes
