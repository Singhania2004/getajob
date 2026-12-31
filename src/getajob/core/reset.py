"""Start over with an empty app. Nothing is erased: the old data is moved into a backup folder."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from getajob.config import Settings
from getajob.core.db import migrate

# The database comes first: if something still has it open, nothing else has been moved yet.
_MOVED = (
    "getajob.db", "getajob.db-wal", "getajob.db-shm", "profile.yaml", "searches.yaml", "sources",
    "applications", "skill_gaps.yaml",
)  # fmt: skip


class ResetError(Exception):
    """Nothing was changed; the message says what to do."""


def start_over(settings: Settings) -> Path | None:
    """Returns the backup folder, or None if there was nothing to move."""
    found = [p for name in _MOVED if (p := settings.data_dir / name).exists()]
    if not found:
        return None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    folder = settings.data_dir / "backups" / f"start-over-{stamp}"
    folder.mkdir(parents=True)
    moved: list[Path] = []
    try:
        for path in found:
            path.rename(folder / path.name)
            moved.append(path)
    except OSError as exc:
        for path in moved:
            (folder / path.name).rename(path)
        folder.rmdir()
        raise ResetError(
            f"{path.name} is in use, so nothing was changed. Close the getajob page (Ctrl+C in "
            "its terminal) and any open resume, then try again."
        ) from exc
    migrate(settings)
    return folder
