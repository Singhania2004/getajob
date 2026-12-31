"""Ask Windows to start the daily search, and show its notification.

It uses the Task Scheduler that comes with Windows, for the current user only: no admin rights, no
password, and nothing of getajob has to stay running.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from xml.sax.saxutils import escape

from getajob.config import Settings
from getajob.core.jobs import runs

log = logging.getLogger("getajob.schedule")

TASK = "getajob daily search"
DEFAULT_TIME = "09:00"
APP_ID = "getajob"
_APP_KEY = rf"Software\Classes\AppUserModelId\{APP_ID}"
_XML = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>{about}</Description></RegistrationInfo>
  <Triggers><CalendarTrigger><StartBoundary>{start}</StartBoundary>
    <ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay></CalendarTrigger></Triggers>
  <Principals><Principal id="Author"><LogonType>InteractiveToken</LogonType>
    <RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT4H</ExecutionTimeLimit>
  </Settings>
  <Actions Context="Author"><Exec><Command>{command}</Command>
    <Arguments>-m getajob daily</Arguments>
    <WorkingDirectory>{folder}</WorkingDirectory></Exec></Actions>
</Task>
"""
# The text comes in through the environment, so nothing in it can be run.
_TOAST = """
$null = [Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime]
$null = [Windows.Data.Xml.Dom.XmlDocument,Windows.Data.Xml.Dom,ContentType=WindowsRuntime]
$x = New-Object Windows.Data.Xml.Dom.XmlDocument
$x.LoadXml($env:GETAJOB_TOAST)
$t = New-Object Windows.UI.Notifications.ToastNotification $x
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($env:GETAJOB_APP).Show($t)
"""  # noqa: E501


class ScheduleError(Exception):
    """Nothing was changed; the message says why."""


def available() -> bool:
    return os.name == "nt"


def _run(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Without a window flashing up."""
    return subprocess.run(
        args, capture_output=True, text=True, errors="replace", timeout=60,
        stdin=subprocess.DEVNULL, env={**os.environ, **(env or {})},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )  # fmt: skip


def _task_xml(settings: Settings, at: str, now: datetime) -> str:
    hour, minute = map(int, at.split(":"))
    start = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if start <= now:  # a start in the past could make Windows run it at once
        start += timedelta(days=1)
    folder = settings.config_path.parent if settings.config_path else Path.cwd()
    # pythonw is Python without a console window.
    command = Path(sys.executable).with_name("pythonw.exe")
    return _XML.format(
        about="Looks for new jobs once a day. Turn it off in getajob, under What I want.",
        start=start.isoformat(), command=escape(str(command)), folder=escape(str(folder)),
    )  # fmt: skip


def status() -> str | None:
    """The time it runs at, such as '09:00', or None if it is off."""
    if not available():
        return None
    found = _run("schtasks", "/Query", "/TN", TASK, "/XML")
    time = re.search(r"<StartBoundary>[\d-]+T(\d\d:\d\d)", found.stdout)
    return time[1] if found.returncode == 0 and time else None


def turn_on(settings: Settings, at: str = DEFAULT_TIME) -> str:
    """Create the task, or change its time. Returns the time."""
    if not available():
        raise ScheduleError(
            "This works on Windows only so far. Elsewhere, let cron run: getajob daily"
        )
    try:
        at = datetime.strptime(at.strip(), "%H:%M").strftime("%H:%M")
    except ValueError as exc:
        raise ScheduleError("Give the time as hours and minutes, for example 09:00.") from exc
    with tempfile.TemporaryDirectory() as folder:
        file = Path(folder) / "task.xml"
        file.write_text(_task_xml(settings, at, datetime.now()), encoding="utf-16")
        made = _run("schtasks", "/Create", "/TN", TASK, "/XML", str(file), "/F")
    if made.returncode != 0:
        log.error("schtasks: %s", made.stderr.strip())
        raise ScheduleError(f"Windows did not accept the task: {made.stderr.strip()[:200]}")
    _name_app(True)
    runs.set_daily(settings, True)
    return at


def turn_off(settings: Settings) -> None:
    if status() is not None:
        gone = _run("schtasks", "/Delete", "/TN", TASK, "/F")
        if gone.returncode != 0:
            raise ScheduleError(f"Windows did not remove the task: {gone.stderr.strip()[:200]}")
        _name_app(False)
    runs.set_daily(settings, False)


def _name_app(on: bool) -> None:
    """Notifications need a sender's name; this makes it 'getajob'."""
    import winreg

    try:
        if on:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _APP_KEY) as key:
                winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, "getajob")
        else:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, _APP_KEY)
    except OSError:
        log.warning("could not change the notification name", exc_info=True)


def notify(text: str) -> None:
    """A missing notification must not fail the search."""
    if not available():
        return
    toast = (
        '<toast><visual><binding template="ToastGeneric"><text>{}</text></binding></visual></toast>'
    )
    try:
        shown = _run(
            "powershell", "-NoProfile", "-NonInteractive", "-Command", _TOAST,
            env={"GETAJOB_TOAST": toast.format(escape(text)), "GETAJOB_APP": APP_ID},
        )  # fmt: skip
        if shown.returncode != 0 or shown.stderr.strip():
            log.warning("notification failed: %s", shown.stderr.strip()[:500])
    except (OSError, subprocess.TimeoutExpired):
        log.warning("notification failed", exc_info=True)
