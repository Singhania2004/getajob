from datetime import date, timedelta

import pytest
from sqlalchemy import select

from getajob.adapters.base import FetchResult, RawJob, Task
from getajob.adapters.details import Detail
from getajob.adapters.jobspy_boards import JobSpyAdapter
from getajob.core.db import make_engine, make_session_factory, migrate
from getajob.core.jobs import discovery
from getajob.core.jobs.listing import list_jobs, title_match
from getajob.core.jobs.models import Job, SourceRun, utcnow
from getajob.core.jobs.store import close_missing, dedupe_key, save_jobs
from getajob.core.search.schema import JobSearch

SEARCH = JobSearch(id="s", name="s", request="nurse", roles=["Staff Nurse"])
TEXT = "Care for patients on a busy ward, keep records, work rotating shifts with the team."


def raw(ext="1", source="indeed", **fields):
    base = {"title": "Staff Nurse", "company": "City Hospital", "locations": ["Leeds, UK"]}
    return RawJob(source=source, external_id=ext, url=f"https://x.test/{ext}", **base | fields)


@pytest.fixture
def session(settings):
    migrate(settings)
    settings.discovery.delay_seconds = 0
    engine = make_engine(settings)
    with make_session_factory(engine)() as s:
        yield s
    engine.dispose()


def test_same_job_from_two_sources_is_merged(session):
    assert len(save_jobs(session, [raw(description=TEXT)])) == 1
    other = raw(
        "9", "linkedin", company="City Hospital Ltd.", description=TEXT + " Apply!",
        locations=["Leeds, England, UK"], salary_min=30000, salary_currency="GBP",
    )  # fmt: skip
    assert save_jobs(session, [other]) == []
    job = session.scalars(select(Job)).one()
    assert {p.source for p in job.postings} == {"indeed", "linkedin"}
    assert job.salary_min == 30000 and len(job.locations) == 2


@pytest.mark.parametrize(
    "different",
    [
        {"locations": ["York, UK"]},
        {"title": "Senior Staff Nurse"},
        {"company": "County Hospital"},
        {"description": "Run the outpatient clinic and manage theatre bookings for surgeons."},
    ],
)
def test_different_jobs_are_not_merged(session, different):
    first = raw(description=TEXT) if "description" in different else raw()
    assert len(save_jobs(session, [first, raw("2", "linkedin", **different)])) == 2


def test_seeing_a_posting_again_updates_without_duplicating(session):
    save_jobs(session, [raw()])
    assert save_jobs(session, [raw(description=TEXT)]) == []
    assert session.scalars(select(Job)).one().description == TEXT


def test_jobs_gone_from_a_company_board_are_closed_and_can_reopen(session):
    a, b = raw("acme:1", "lever"), raw("acme:2", "lever", title="Cook")
    other = raw("acme-uk:1", "lever", title="Driver")
    save_jobs(session, [a, b, other])
    assert close_missing(session, "lever", "acme", {"acme:1"}) == 1
    titles = {j["title"] for j in list_jobs(session)["jobs"]}
    assert titles == {"Staff Nurse", "Driver"}
    save_jobs(session, [b])
    assert list_jobs(session)["total"] == 3


def test_listing_ranks_and_applies_exclusions(session):
    today = date.today()
    save_jobs(
        session,
        [
            raw("1", posted_at=today - timedelta(3)),
            raw("2", title="Staff Nurse (Nights)", posted_at=today, description="night shift only"),
            raw("3", title="Staff Nurse, ICU", locations=["Paris, France"], posted_at=today),
            raw("4", title="Staff Accountant"),
            raw("5", title="Staff Nurse Lead", company="Bad Care Inc"),
        ],
    )
    search = SEARCH.model_copy(
        update={
            "locations": JobSearch.model_validate(
                {**SEARCH.model_dump(), "locations": {"values": ["Leeds, UK"]}}
            ).locations,
            "exclude_companies": ["bad care"],
            "exclude_keywords": ["night shift"],
        }
    )
    result = list_jobs(session, search)
    assert [j["title"] for j in result["jobs"]] == ["Staff Nurse", "Staff Nurse, ICU"]
    assert result["loose_title_matches_not_shown"] == 1
    assert list_jobs(session, search, include_loose=True)["total"] == 3
    assert list_jobs(session, query="accountant")["total"] == 1
    assert list_jobs(session, company="city")["total"] == 4


def test_preferred_and_remote_locations_rank_first(session):
    save_jobs(
        session,
        [
            raw("1", locations=["York, UK"], posted_at=date.today()),
            raw("2", locations=["Leeds, UK"]),
            raw("3", locations=["Remote, UK"], work_mode="remote", company="Tele"),
            # Remote, but only from Norway: no use to someone in the UK.
            raw("4", locations=["Oslo"], work_mode="remote", company="Fjord"),
        ],
    )
    wanted = {"locations": {"values": ["Leeds, UK", "UK"]}, "work_modes": {"values": ["remote"]}}
    search = JobSearch.model_validate({**SEARCH.model_dump(), **wanted})
    ids = [next(iter(j["urls"].values()))[-1] for j in list_jobs(session, search)["jobs"]]
    assert ids == ["3", "2", "1", "4"]


def test_helpers():
    assert dedupe_key("Acme Pvt. Ltd.", "C++ Dev") == dedupe_key("ACME", "c++ dev")
    assert dedupe_key("Acme", "C++ Dev") != dedupe_key("Acme", "C Dev")
    assert title_match("Senior Staff Nurse", ["Midwife", "Staff Nurse"]) == 1


class FakeAdapter:
    def __init__(self, **results):
        self.results, self.calls = results, []

    def tasks(self, searches):
        return [
            Task(s, f"{s}|{i}", {}) for s, rs in self.results.items() for i in range(len(rs))
        ], []

    def fetch(self, task):
        self.calls.append(task.key)
        result = self.results[task.source][int(task.key.split("|")[1])]
        if isinstance(result, Exception):
            raise result
        return result


BLOCK = FetchResult(error="429", blocked=True)


def run(settings, adapter):
    return discovery.discover(settings, [SEARCH], adapters=[adapter])


def test_one_failing_source_does_not_stop_the_others(settings, session):
    good = FetchResult([raw(description=TEXT)])
    report = run(settings, FakeAdapter(bad=[RuntimeError("boom")], good=[good]))
    assert report["new_jobs"] == 1 and "boom" in report["sources"]["bad"]["errors"][0]
    assert {r.source: r.status for r in session.scalars(select(SourceRun))} == {
        "bad": "error",
        "good": "ok",
    }


def test_block_stops_the_source_and_cools_it_down(settings, session):
    adapter = FakeAdapter(board=[BLOCK, FetchResult()], fine=[FetchResult()])
    run(settings, adapter)
    assert sorted(adapter.calls) == ["board|0", "fine|0"]
    report = run(settings, adapter)
    assert "cooling_down_until" in report["sources"]["board"]
    assert adapter.calls.count("board|0") == 1 and adapter.calls.count("fine|0") == 2


def test_cooldown_doubles_and_resets_after_success(settings, session):
    def add(status):
        session.add(SourceRun(source="b", task_key="k", status=status))
        session.commit()

    def wait():
        until = discovery.cooldown_until(session, "b")
        return until and round((until - utcnow()).total_seconds())

    add("blocked")
    assert 55 <= wait() <= 60
    add("blocked")
    add("blocked")
    assert 235 <= wait() <= 240
    add("ok")
    assert wait() is None


def test_query_cap_rotates_through_everything(settings, session):
    settings.discovery.max_queries_per_source = 2
    adapter = FakeAdapter(board=[FetchResult() for _ in range(5)])
    first = run(settings, adapter)
    assert first["sources"]["board"]["queries_left_for_next_run"] == 3
    run(settings, adapter)
    run(settings, adapter)
    assert adapter.calls == [f"board|{i}" for i in (0, 1, 2, 3, 4, 0)]


def test_descriptions_only_for_relevant_jobs_and_stop_when_blocked(settings, session, monkeypatch):
    asked = []

    def refuse(url, proxy=None):
        asked.append(url)
        return Detail(None, "HTTP 429", True)

    monkeypatch.setattr(discovery, "fetch_detail", refuse)
    jobs = [raw("1"), raw("2", company="Other"), raw("3", title="Plumber")]
    report = run(settings, FakeAdapter(indeed=[FetchResult(jobs)]))
    assert len(asked) == 1 and report["descriptions"] == {"failed": 1}
    assert discovery.cooldown_until(session, "indeed:pages")
    assert discovery.cooldown_until(session, "indeed") is None  # searching may continue


def test_descriptions_missed_by_a_block_are_fetched_next_time(settings, session, monkeypatch):
    replies = [Detail(None, "HTTP 429", True), Detail(TEXT), Detail(None, "no description")]
    monkeypatch.setattr(discovery, "fetch_detail", lambda url, proxy=None: replies.pop(0))
    run(settings, FakeAdapter(indeed=[FetchResult([raw("1"), raw("2", company="Other")])]))
    monkeypatch.setattr(discovery, "cooldown_until", lambda *_: None)
    assert run(settings, FakeAdapter(x=[FetchResult()]))["descriptions"] == {
        "fetched": 1,
        "failed": 1,
    }
    assert run(settings, FakeAdapter(x=[FetchResult()]))["descriptions"] == {}  # not retried yet


def test_company_boards_are_not_stored_whole(settings, session):
    jobs = [
        raw("acme:1", "lever"),
        raw("acme:2", "lever", title="Sales Director"),
        raw("acme:3", "lever", title="Charge Nurse"),  # close enough to look at
        raw("acme:4", "lever", title="Night Nurse", posted_at=date(2020, 1, 1)),
    ]
    adapter = FakeAdapter(lever=[FetchResult(jobs, complete_board="acme")])
    assert run(settings, adapter)["new_jobs"] == 2
    assert {j["title"] for j in list_jobs(session)["jobs"]} == {"Staff Nurse", "Charge Nurse"}


@pytest.mark.parametrize(
    ("detail", "expected"),
    [
        (Detail(error="HTTP 404", closed=True), "closed"),
        (Detail(TEXT), "open"),
        (Detail(error="HTTP 429", blocked=True), "unknown"),
        (Detail(error="no description on the page"), "unknown"),
    ],
)
def test_checking_whether_a_job_is_open(settings, session, monkeypatch, detail, expected):
    [job] = save_jobs(session, [raw()])
    session.commit()
    monkeypatch.setattr(discovery, "fetch_detail", lambda url, proxy=None: detail)
    assert discovery.check_open(settings, job.id) == expected
    assert list_jobs(session)["total"] == (0 if expected == "closed" else 1)


@pytest.mark.parametrize(
    ("employer", "board", "expected"),
    [
        (Detail(closed=True), Detail(TEXT), "closed"),  # the employer knows best
        (Detail(page_title="Staff Nurse | Careers"), Detail(closed=True), "open"),
        (Detail(page_title="Careers"), Detail(TEXT), "open"),
        (Detail(page_title="Careers"), Detail(blocked=True), "unknown"),
        (Detail(error="HTTP 500"), Detail(closed=True), "closed"),
    ],
)
def test_the_employers_page_decides(settings, session, monkeypatch, employer, board, expected):
    [job] = save_jobs(session, [raw(apply_url="https://employer.test/1")])
    session.commit()

    def answer(url, proxy=None, public_only=False):
        assert public_only == ("employer" in url)
        return employer if public_only else board

    monkeypatch.setattr(discovery, "fetch_detail", answer)
    assert discovery.check_open(settings, job.id) == expected
    session.refresh(job)
    assert job.check_result == expected and job.checked_at


def test_recheck_skips_what_was_just_checked(settings, session, monkeypatch):
    settings.discovery.delay_seconds = 0
    jobs = save_jobs(session, [raw("1"), raw("2", company="Other")])
    session.commit()
    ids = [j.id for j in jobs]
    assert sum(discovery.recheck(settings, ids).values()) == 0  # a search has just seen them
    for job in jobs:
        job.postings[0].last_seen = utcnow() - timedelta(days=3)
    session.commit()
    replies = {"1": Detail(closed=True), "2": Detail(TEXT)}
    monkeypatch.setattr(discovery, "fetch_detail", lambda url, proxy=None: replies[url[-1]])
    assert discovery.recheck(settings, ids) == {"open": 1, "closed": 1, "unknown": 0}
    # A board lists the closed one again: it is checked at once, the open one is left alone.
    save_jobs(session, [raw("1")])
    session.commit()
    assert discovery.recheck(settings, ids) == {"open": 0, "closed": 1, "unknown": 0}


def test_new_means_found_by_the_latest_search(session):
    def ran(hours, source="b"):
        when = utcnow() - timedelta(hours=hours)
        session.add(SourceRun(source=source, task_key="k", status="ok", finished_at=when))
        session.commit()
        return when

    ran(48)
    assert discovery.last_search_start(session) is None  # nothing earlier to compare with
    first = ran(5)
    ran(4.9)
    ran(1, "b:pages")  # reading job pages is not a search
    since = discovery.last_search_start(session)
    assert first - timedelta(minutes=2) < since < first


def test_a_blocked_source_leaves_the_attempts_to_others(settings, session, monkeypatch):
    settings.discovery.max_details = 1
    settings.discovery.delay_seconds = 0
    session.add(SourceRun(source="indeed:pages", task_key="k", status="blocked"))
    save_jobs(session, [raw("1"), raw("nk-2", "naukri", company="Other")])
    session.commit()
    monkeypatch.setattr(discovery, "naukri_detail", lambda external_id, proxy=None: Detail(TEXT))
    assert discovery.fetch_descriptions(settings, [SEARCH]) == {"fetched": 1}


def test_ruled_out_jobs_are_not_opened(settings, session, monkeypatch):
    search = JobSearch.model_validate(SEARCH.model_dump() | {"seniority": {"values": ["entry"]}})
    save_jobs(session, [raw("1", title="Head Staff Nurse"), raw("2", company="Other")])
    session.commit()
    opened = []

    def answer(url, proxy=None):
        opened.append(url)
        return Detail(TEXT)

    monkeypatch.setattr(discovery, "fetch_detail", answer)
    assert discovery.fetch_descriptions(settings, [search]) == {"fetched": 1}
    assert opened == ["https://x.test/2"]


def test_every_run_asks_for_internships_and_other_jobs(settings, session):
    roles = ["Nurse", "Carer", "Midwife", "Medic", "Nursing Intern", "Care Intern"]
    search = JobSearch.model_validate(
        SEARCH.model_dump() | {"roles": roles, "locations": {"values": ["Lyon, France"]}}
    )
    settings.jobspy.sites = ["glassdoor"]
    tasks, _ = JobSpyAdapter(settings).tasks([search])
    for _ in range(4):  # also once every title has had its turn
        chosen = discovery._least_recent_first(session, tasks)[:2]
        assert sorted(t.params["internship"] for t in chosen) == [False, True]
        for task in chosen:
            session.add(SourceRun(source=task.source, task_key=task.key, status="ok"))
        session.commit()
