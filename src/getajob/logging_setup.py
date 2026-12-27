"""Logging setup.

IMPORTANT: the MCP server speaks JSON-RPC over stdout, so logs must NEVER go to stdout.
Everything goes to stderr and to a rotating file under ``<data_dir>/logs``.
"""

from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler

from getajob.config import Settings

_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
_configured = False


def configure_logging(settings: Settings) -> None:
    global _configured
    if _configured:
        return
    settings.log_dir.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger("getajob")
    root.setLevel(settings.log_level)
    root.propagate = False

    formatter = logging.Formatter(_FORMAT)
    stderr = logging.StreamHandler(sys.stderr)
    stderr.setFormatter(formatter)
    file_handler = RotatingFileHandler(
        settings.log_dir / "getajob.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    root.handlers[:] = [stderr, file_handler]
    _configured = True
