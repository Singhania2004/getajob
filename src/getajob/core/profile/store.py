"""Profile storage: ``profile.yaml`` is the source of truth, the DB keeps every version."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from getajob.config import Settings
from getajob.core.db import ProfileVersion, make_engine, make_session_factory
from getajob.core.files import format_errors, read_yaml, write_yaml
from getajob.core.profile.conflicts import decisions, resolve_conflicts
from getajob.core.profile.grounding import check_profile, user_stated
from getajob.core.profile.ids import assign_ids, duplicate_ids
from getajob.core.profile.ingest import load_sources
from getajob.core.profile.schema import Bullet, Evidence, Fact, Profile, Skill

_HEADER = """\
# Your candidate profile. Edit freely: your edits are trusted and need no evidence.
# - Leave `id` values alone; omit `id` on anything you add and one will be assigned.
# - The file is rewritten when the profile is saved, so comments you add are not kept.
"""


class ProfileError(Exception):
    """The profile could not be read or saved; the message says how to fix it."""


def dump_profile(profile: Profile) -> dict[str, Any]:
    def prune(node: Any) -> Any:
        if isinstance(node, dict):
            return {k: prune(v) for k, v in node.items() if v or k not in ("conflicts", "lacks")}
        return [prune(v) for v in node] if isinstance(node, list) else node

    return prune(profile.model_dump(mode="json", exclude_none=True))


def _read_yaml(path: Path) -> Profile | None:
    if not path.is_file():
        return None
    try:
        profile = Profile.model_validate(read_yaml(path))
    except ValidationError as exc:
        raise ProfileError(f"{path} is invalid: {format_errors(exc)}") from exc
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise ProfileError(f"{path} is not valid YAML: {exc}") from exc
    if dupes := duplicate_ids(profile):
        raise ProfileError(f"{path} has duplicate ids: {dupes}. Remove the id on the new items.")
    return profile


def _write_yaml(path: Path, profile: Profile) -> None:
    write_yaml(path, _HEADER, dump_profile(profile))


def _versions(session: Session) -> list[ProfileVersion]:
    return list(session.scalars(select(ProfileVersion).order_by(ProfileVersion.id)))


def _commit_version(session: Session, path: Path, profile: Profile, origin: str) -> int:
    row = ProfileVersion(origin=origin, content=dump_profile(profile))
    session.add(row)
    session.flush()
    _write_yaml(path, profile)  # before commit: a failed write leaves no orphan version
    session.commit()
    return row.id


def _load(session: Session, path: Path) -> tuple[Profile | None, int | None, set[str]]:
    versions = _versions(session)
    used = {
        item.id for v in versions for item in Profile.model_validate(v.content).items() if item.id
    }
    profile = _read_yaml(path)
    if profile is None:
        return None, None, used
    latest = versions[-1] if versions else None
    if latest and Profile.model_validate(latest.content) == profile:
        return profile, latest.id, used
    # The user edited the file: give new items IDs and record the edit as a version.
    previous = Profile.model_validate(latest.content) if latest else None
    assign_ids(profile, previous, used)
    return profile, _commit_version(session, path, profile, "manual_edit"), used


def _session(settings: Settings) -> tuple[Any, Session]:
    engine = make_engine(settings)
    return engine, make_session_factory(engine)()


def load_profile(settings: Settings) -> tuple[Profile | None, int | None]:
    """Current profile and version, picking up any hand edits to profile.yaml."""
    engine, session = _session(settings)
    try:
        with session:
            profile, version, _ = _load(session, settings.profile_path)
            return profile, version
    finally:
        engine.dispose()


def _changes(old: Profile | None, new: Profile) -> dict[str, list[str]]:
    before = {i.id: i.model_dump(exclude={"bullets"}) for i in old.items()} if old else {}
    after = {i.id: i.model_dump(exclude={"bullets"}) for i in new.items()}
    return {
        "added": [i for i in after if i not in before],
        "removed": [i for i in before if i not in after],
        "changed": [i for i in after if i in before and after[i] != before[i]],
    }


def save_profile(
    settings: Settings, profile: Profile, base_version: int | None = None
) -> dict[str, Any]:
    """Verify and save. Nothing is written if any check fails."""
    profile = profile.model_copy(deep=True)
    engine, session = _session(settings)
    try:
        with session:
            current, version, used = _load(session, settings.profile_path)
            if version != base_version:
                return _rejected(
                    f"base_version is {base_version} but the current version is {version}. "
                    "Call get_profile, reapply your changes to it, and save with its version."
                )
            known = {i.id for i in current.items()} if current else set()
            errors = [
                f"unknown id {i.id!r}: omit id on new items"
                for i in profile.items()
                if i.id and i.id not in known
            ]
            errors += [f"duplicate id {d!r}" for d in duplicate_ids(profile)]
            if errors:
                return _rejected(*errors)

            if current:  # an answer is not lost because Claude left it out
                profile.lacks = list(dict.fromkeys([*current.lacks, *profile.lacks]))
            assign_ids(profile, current, used)
            if errors := resolve_conflicts(profile, current, settings.primary_source):
                return _rejected(*errors)
            if errors := check_profile(profile, load_sources(settings), current):
                return _rejected(*errors)

            changes = _changes(current, profile)
            if current is None or current != profile:
                version = _commit_version(session, settings.profile_path, profile, "claude")
            return {
                "saved": True,
                "version": version,
                "path": str(settings.profile_path),
                "changes": changes,
                "decisions": decisions(profile),
                "user_stated": user_stated(profile),
            }
    finally:
        engine.dispose()


def edit_profile(settings: Settings, change: Callable[[Profile], None]) -> None:
    """The user's own edit. It is trusted, like an edit of profile.yaml."""
    engine, session = _session(settings)
    try:
        with session:
            profile, _, _ = _load(session, settings.profile_path)
            if profile is None:
                raise ProfileError("There is no profile yet. Build it first.")
            profile = profile.model_copy(deep=True)
            change(profile)
            try:
                profile = Profile.model_validate(profile.model_dump())
            except ValidationError as exc:
                raise ProfileError(f"Not saved: {format_errors(exc)}") from exc
            _write_yaml(settings.profile_path, profile)
            _load(session, settings.profile_path)  # gives new items an id and keeps a version
    finally:
        engine.dispose()


def add_answers(settings: Settings, facts: list[Fact], lacks: list[str]) -> dict[str, Any]:
    """Add what the user said in answer to a question, checked like any other item."""
    profile, version = load_profile(settings)
    if profile is None:
        return _rejected("There is no profile yet. Build it first.")
    profile = profile.model_copy(deep=True)
    parents = {e.id: e for e in (*profile.experience, *profile.projects)}
    names = {s.name.casefold() for s in profile.skills}
    for fact in facts:
        evidence = [Evidence(source="user", quote=fact.quote)]
        if fact.entry_id is None:
            if fact.text.casefold() not in names:
                category = fact.category or None
                skill = Skill(name=fact.text, category=category, evidence=evidence)
                profile.skills.append(skill)
        elif parent := parents.get(fact.entry_id):
            parent.bullets.append(Bullet(text=fact.text, evidence=evidence))
        else:
            return _rejected(f"unknown entry_id {fact.entry_id!r}")
    profile.lacks = list(dict.fromkeys([*profile.lacks, *lacks]))
    return save_profile(settings, profile, version)


def _rejected(*errors: str) -> dict[str, Any]:
    return {"saved": False, "errors": list(errors)}
