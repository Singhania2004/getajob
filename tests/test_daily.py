import json
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from subprocess import CompletedProcess

import pytest
from starlette.testclient import TestClient

from getajob.adapters.base import FetchResult, Task
from getajob.core import schedule, shortlist
from getajob.core.jobs import daily, discovery, runs, service
from getajob.core.jobs.models import SourceRun, utcnow
from getajob.web import app as web
from test_shortlist import raw, ready, store  # noqa: F401


class Windows:
    """Stands in for the Task Scheduler, so that no test touches the real one."""

    def __init__(self):
        self.task, self.fails = None, False

    def __call__(self, program, action, *args, env=None):
        assert program == "schtasks" and schedule.TASK in args
        if self.fails:
            return CompletedProcess([], 1, "", "Access is denied.")
        if action == "/Create":
            with open(args[args.index("/XML") + 1], encoding="utf-16") as file:
                self.task = file.read()
        elif self.task is None:
            return CompletedProcess([], 1, "", "not found")
        elif action == "/Delete":
            self.task = None
        return CompletedProcess([], 0, self.task or "", "")


@pytest.fixture(autouse=True)
def windows(monkeypatch):
    fake = Windows()
    monkeypatch.setattr(schedule, "_run", fake)
    monkeypatch.setattr(schedule, "_name_app", lambda on: None)
    monkeypatch.setattr(schedule, "available", lambda: True)
    monkeypatch.setattr(daily, "_online", lambda: True)
    return fake


class Boards:
    def __init__(self, **results):
        self.results = results

    def tasks(self, searches):
        return [Task(s, s, {}, None) for s in self.results], []

    def fetch(self, task):
        return self.results[task.source]


@pytest.fixture
def boards(ready, monkeypatch):  # noqa: F811
    """Sets what the sites answer; ``seen`` collects the settings each search ran with."""
    original, seen = discovery.discover, []
    ready.discovery.delay_seconds = 0
    ready.discovery.source_delays = {}

    def answer(**results):
        def discover(settings, searches, sources=None):
            seen.append(settings)
            return original(settings, searches, sources, [Boards(**results)])

        monkeypatch.setattr(discovery, "discover", discover)
        monkeypatch.setattr(discovery, "recheck", lambda s, ids: {"closed": 0})

    answer.seen = seen
    return answer


def an_hour_later(settings):
    with shortlist.open_session(settings) as session:
        for row in session.query(SourceRun):
            row.finished_at = utcnow() - timedelta(hours=2)
        session.commit()


def test_a_daily_run_tells_what_is_new(ready, boards):  # noqa: F811
    boards(
        indeed=FetchResult([raw("1"), raw("2", title="Senior Staff Nurse")]),
        linkedin=FetchResult(error="429 (blocked)", blocked=True),
    )
    told = []
    assert daily.run(ready, told.append) == "Found 2 new jobs, 1 of them passed the filters."
    assert told == ["1 new job passed your filters. Open getajob to review them."]
    assert boards.seen[0].discovery.max_seconds == daily.SEARCH_SECONDS
    assert ready.discovery.max_seconds == 90  # a search by hand stays short
    run = runs.last(ready)
    assert (run["new"], run["refused"], run["problem"]) == (2, ["LinkedIn"], "")

    assert daily.run(ready, told.append).startswith("Skipped")  # within the hour
    an_hour_later(ready)
    daily.run(ready, told.append)
    assert len(told) == 1  # nothing new, so it stays quiet


def test_two_searches_never_run_at_once(ready, boards):  # noqa: F811
    boards(indeed=FetchResult([raw("1")]))
    with runs.only_search(ready):
        assert runs.is_running(ready)
        assert daily.run(ready, print) == "Skipped: A search is already running."
        with pytest.raises(runs.SearchBusy):
            service.discover(ready)
        with TestClient(web.create_app(ready), base_url="http://127.0.0.1:8765") as client:
            assert "already running" in client.post("/search").text
    assert not runs.is_running(ready) and not boards.seen
    assert service.discover(ready)["new_jobs"] == 1


def test_no_connection_is_waited_for_then_recorded(ready, monkeypatch):  # noqa: F811
    clock = iter([0, 60, 10**6])
    monkeypatch.setattr(daily, "_online", lambda: False)
    monkeypatch.setattr(daily.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(daily.time, "sleep", lambda s: None)
    assert daily.run(ready, print) == "No internet connection."
    assert "no internet" in runs.last(ready)["problem"]


def test_a_crash_is_recorded(ready, monkeypatch):  # noqa: F811
    def crash(*args):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(discovery, "discover", crash)
    with pytest.raises(RuntimeError):
        service.discover(ready)
    assert runs.last(ready)["problem"] == "The search failed: RuntimeError."
    assert not runs.is_running(ready)


def test_days_without_success_are_shown(ready, boards):  # noqa: F811
    def days_ago(n):
        return (datetime.now(UTC) - timedelta(days=n)).isoformat()

    assert runs.failing(ready) is None  # it is off
    schedule.turn_on(ready)
    assert runs.failing(ready) is None  # it has only just been turned on
    runs._put(ready, "daily_since", days_ago(9))
    assert "did not start it" in runs.failing(ready)
    boards(indeed=FetchResult(error="Site moved"))
    service.discover(ready)
    assert runs.failing(ready) == "Site moved"
    with TestClient(web.create_app(ready), base_url="http://127.0.0.1:8765") as client:
        assert "Site moved" in client.get("/").text

    runs._put(ready, "last_search", json.dumps(runs.last(ready) | {"ok_at": days_ago(1)}))
    assert runs.failing(ready) is None


def test_the_employer_is_named_when_its_site_refuses():
    sources = {
        "eightfold:jobs.acme.test": {"blocked": True, "errors": ["Acme: HTTP 429"]},
        "naukri": {"cooling_down_until": "2027-01-01"},
        "indeed": {"errors": ["TimeoutError"]},
    }
    assert runs._refused(sources) == ["Acme", "Naukri"]


def test_turning_it_on_and_off(ready, windows):  # noqa: F811
    assert schedule.status() is None
    assert schedule.turn_on(ready, "7:05") == "07:05" == schedule.status()
    schedule.turn_on(ready, "18:30")
    assert schedule.status() == "18:30"
    schedule.turn_off(ready)
    assert windows.task is None and schedule.status() is None
    schedule.turn_off(ready)  # twice does no harm


def test_the_task_runs_missed_searches_and_never_wakes_the_computer(settings, tmp_path):
    settings.config_path = tmp_path / "a & b" / "config.toml"
    now = datetime(2027, 1, 5, 12, 0)
    root = ET.fromstring(schedule._task_xml(settings, "09:00", now).partition("?>")[2])
    found = {e.tag.partition("}")[2]: e.text for e in root.iter()}
    assert found["StartBoundary"] == "2027-01-06T09:00:00"  # today's time has passed
    assert (found["StartWhenAvailable"], found["WakeToRun"]) == ("true", "false")
    assert found["DisallowStartIfOnBatteries"] == "false"
    assert found["Command"].endswith("pythonw.exe") and found["Arguments"] == "-m getajob daily"
    assert found["WorkingDirectory"] == str(tmp_path / "a & b")


def test_the_switch_on_the_page(ready, windows):  # noqa: F811
    store(ready, raw("1"))
    with TestClient(web.create_app(ready), base_url="http://127.0.0.1:8765") as client:
        assert "Turn on" in client.get("/searches").text
        assert "every day at 08:15" in client.post(
            "/daily", data={"action": "on", "at": "08:15"}
        ).text  # fmt: skip
        assert "for example 09:00" in client.post("/daily", data={"action": "on", "at": "x"}).text
        assert schedule.status() == "08:15"
        evil = {"origin": "https://evil.test"}
        assert client.post("/daily", data={"action": "off"}, headers=evil).status_code == 403
        client.post("/daily", data={"action": "off"})
        assert windows.task is None
        windows.fails = True
        assert (
            "Access is denied" in client.post("/daily", data={"action": "on", "at": "09:00"}).text
        )


def test_a_notification_is_data_and_its_failure_is_harmless(monkeypatch):
    shown = []

    def powershell(*args, env):
        shown.append((args[-1], env["GETAJOB_TOAST"]))
        return CompletedProcess([], 1, "", "no notifications here")

    monkeypatch.setattr(schedule, "_run", powershell)
    schedule.notify("3 <new> & 'good' jobs")
    script, toast = shown[0]
    assert "good" not in script and ET.fromstring(toast).find(".//text").text.startswith("3 <new>")
