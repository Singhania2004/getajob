"""Ask an AI one question and get structured data back. It gets no tools and no files."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from threading import Event
from typing import Any, Protocol

from getajob.config import Settings


class AIError(Exception):
    """The AI could not do it; the message is meant for the user."""


class Stopped(Exception):
    """The user pressed Stop."""


class Provider(Protocol):
    batch: int  # adverts per quick read

    def ask(
        self, system: str, prompt: str, schema: dict[str, Any], quick: bool, stop: Event
    ) -> tuple[Any, int]:
        """The answer and the tokens it used."""


class ClaudeCode:
    """The user's own installed and signed-in Claude Code, run once per question."""

    batch = 30
    timeout = 600

    def __init__(self, settings: Settings):
        self.models = {True: settings.ai.quick_model, False: settings.ai.full_model}

    def _command(self) -> str:
        if path := shutil.which("claude"):
            return path
        raise AIError("Claude Code is not installed. Get it at code.claude.com, then sign in.")

    def _start(self, args: list[str], folder: str) -> subprocess.Popen:
        return subprocess.Popen(
            [self._command(), *args],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            encoding="utf-8", errors="replace", cwd=folder,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )  # fmt: skip

    def ask(
        self, system: str, prompt: str, schema: dict[str, Any], quick: bool, stop: Event
    ) -> tuple[Any, int]:
        args = [
            "-p", "--model", self.models[quick], "--output-format", "json",
            "--json-schema", json.dumps(schema), "--system-prompt", system,
            # Adverts are hostile input, so the AI can do nothing but answer.
            "--tools", "", "--strict-mcp-config", "--setting-sources", "",
            "--no-session-persistence",
        ]  # fmt: skip
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            process = self._start(args, folder)
            deadline, given = time.monotonic() + self.timeout, prompt
            while True:
                try:
                    out, err = process.communicate(given, timeout=0.5)
                    break
                except subprocess.TimeoutExpired:
                    given = None
                    if stop.is_set() or time.monotonic() > deadline:
                        process.kill()
                        process.communicate()
                        if stop.is_set():
                            raise Stopped from None
                        raise AIError("Claude took too long. Try again.") from None
        return _read_reply(out, err)

    def status(self) -> tuple[bool, str]:
        """Whether it can be used, and how it is paid for."""
        try:
            process = self._start(["auth", "status"], os.path.expanduser("~"))
            out, _ = process.communicate(timeout=20)
            found = json.loads(out)
        except AIError as exc:
            return False, str(exc)
        except (subprocess.TimeoutExpired, ValueError, OSError):
            return False, "Could not check Claude Code. Run `claude` in a terminal once."
        if not found.get("loggedIn"):
            return False, "Claude Code is not signed in. Run `claude` in a terminal and sign in."
        if plan := found.get("subscriptionType"):
            return True, f"Claude Code, on your {plan.capitalize()} plan"
        return True, "Claude Code, billed to your API key"


def _read_reply(out: str, err: str) -> tuple[Any, int]:
    try:
        reply = json.loads(out)
    except ValueError:
        detail = (err or out).strip().splitlines()
        raise AIError(f"Claude did not answer. {detail[-1][:300] if detail else ''}") from None
    if reply.get("is_error") or reply.get("structured_output") is None:
        said = str(reply.get("result") or reply.get("subtype") or "no reason given")
        raise AIError(f"Claude could not finish: {said[:300]}")
    usage = reply.get("usage") or {}
    kinds = ("input_tokens", "cache_creation_input_tokens", "output_tokens")
    return reply["structured_output"], sum(usage.get(k) or 0 for k in kinds)


def get_provider(settings: Settings) -> ClaudeCode:
    return ClaudeCode(settings)
