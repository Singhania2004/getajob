"""Health check shared by the CLI and the MCP ``health`` tool."""

from __future__ import annotations

import platform
from typing import Any

from sqlalchemy import text

from getajob import __version__
from getajob.config import Settings
from getajob.core.db import is_migrated, make_engine


def check_health(settings: Settings) -> dict[str, Any]:
    report: dict[str, Any] = {
        "status": "ok",
        "version": __version__,
        "python": platform.python_version(),
        "config_file": str(settings.config_path) if settings.config_path else None,
        "data_dir": str(settings.data_dir),
        "database": {"path": str(settings.db_path)},
    }
    try:
        engine = make_engine(settings)
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        migrated = is_migrated(engine)
        engine.dispose()
        report["database"].update(reachable=True, migrated=migrated)
        if not migrated:
            report["status"] = "degraded"
            report["hint"] = "Run `getajob init` to create the database schema."
    except Exception as exc:  # report, don't crash: health must always answer
        report["status"] = "error"
        report["database"].update(reachable=False, error=str(exc))
    return report
