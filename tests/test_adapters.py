import json
from datetime import date

import jobspy
import pandas as pd
import pytest
import respx

from getajob.adapters import details
from getajob.adapters.base import employment_types, html_to_text
from getajob.adapters.company_boards import CompanyBoardAdapter
from getajob.adapters.details import fetch_detail, parse_posting
from getajob.adapters.jobspy_boards import JobSpyAdapter, country_of
from getajob.config import ConfigError
from getajob.core.search.schema import JobSearch


def search(**fields):
    return JobSearch.model_validate(
        {"id": "s", "name": "s", "request": "s", "roles": ["Chef"], **fields}
    )


def places(*values):
    return {"values": list(values)}


# --- JobSpy ----------------------------------------------------------------------------


def frame(rows=(), **attrs):
    from jobspy.model import JobPost

    data = pd.DataFrame(list(rows), columns=list(JobPost.model_fields))
    data.attrs = {"errors": {}, "warnings": {}, **attrs}
    return data


ROW = {
    "id": "in-1", "title": "Chef", "company": "Bistro", "job_url": "https://x.test/1",
    "location": "Lyon, France", "date_posted": date(2026, 1, 2), "job_type": "fulltime, contract",
    "is_remote": False, "interval": "monthly", "min_amount": 2000.0, "currency": "EUR",
}  # fmt: skip


@pytest.fixture
def scrape(monkeypatch):
    calls, replies = [], []

    def fake(**kwargs):
        calls.append(kwargs)
        reply = replies.pop(0) if replies else frame()
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(jobspy, "scrape_jobs", fake)
    return calls, replies


def test_boards_are_chosen_by_country(settings):
    adapter = JobSpyAdapter(settings)

    def sites(place):
        return {t.source for t in adapter.tasks([search(locations=places(place))])[0]}

    assert sites("Lyon, France") == {"linkedin", "indeed", "glassdoor", "hellowork"}
    assert sites("Pune, India") == {"linkedin", "indeed", "glassdoor", "naukri"}
    assert sites("Austin, USA") == {"linkedin", "indeed", "glassdoor", "zip_recruiter"}


def test_unknown_country_is_reported_not_guessed(settings):
    tasks, notes = JobSpyAdapter(settings).tasks([search(locations=places("Springfield"))])
    assert {t.source for t in tasks} == {"linkedin"}
    assert any("indeed skipped" in n and "Springfield" in n for n in notes)
    assert country_of("Leeds, UK") == "uk" and country_of(None) is None


def test_remote_searches_cover_the_country_once(settings):
    settings.jobspy.sites = ["glassdoor"]
    wanted = search(
        locations=places("Lyon, France", "Paris, France"), work_modes=places("remote", "onsite")
    )
    tasks, _ = JobSpyAdapter(settings).tasks([wanted, wanted])
    assert [(t.params["location"], t.params["remote"]) for t in tasks] == [
        ("Lyon, France", False),
        ("Paris, France", False),
        ("France", True),
    ]


def test_a_city_or_remote_searches_both_in_turn(settings):
    settings.jobspy.sites = ["glassdoor"]
    wish = {"roles": ["Chef", "Baker"], "locations": places("Lyon, France")}

    def asked(**modes):
        tasks, _ = JobSpyAdapter(settings).tasks([search(**wish, work_modes=modes)])
        return [(t.params["term"], t.params["location"], t.params["remote"]) for t in tasks]

    assert asked(values=["remote"]) == [
        ("Chef", "Lyon, France", False), ("Baker", "France", True),
        ("Chef", "France", True), ("Baker", "Lyon, France", False),
    ]  # fmt: skip
    assert {x[1] for x in asked(values=["remote"], strength="must")} == {"France"}


def test_rows_become_jobs_without_invented_facts(settings, scrape):
    calls, replies = scrape
    guess = {**ROW, "id": "in-2", "salary_source": "estimated"}
    replies.append(frame([ROW, guess, {**ROW, "id": "in-3", "company": None}]))
    adapter = JobSpyAdapter(settings)
    task = adapter.tasks([search(locations=places("Lyon, France"))])[0][0]
    first, second = adapter.fetch(task).jobs
    assert first.employment_types == ["full_time", "contract"]
    assert (first.salary_min, first.salary_max, first.salary_period) == (2000, None, "month")
    assert first.work_mode is None  # "not flagged remote" is not "on-site"
    assert second.salary_min is None  # the board's estimate is not the employer's offer
    assert calls[0]["proxies"] is None and calls[0]["results_wanted"] == 10


def test_roles_are_combined_where_the_board_understands_it(settings):
    settings.jobspy.sites = ["linkedin", "indeed"]
    wish = {"roles": ["Pastry Chef", "Junior Pastry Chef", "Chef Intern"]}
    wish["locations"] = places("Lyon, France", "Paris, France")

    def asked(**more):
        tasks, _ = JobSpyAdapter(settings).tasks([search(**wish, **more)])
        assert len({t.key for t in tasks}) == len(tasks)
        return [t.params["term"] for t in tasks if t.params["location"] == "Lyon, France"]

    assert asked() == ['("Pastry Chef")', 'title:("Pastry Chef")']
    junior, every, *_ = asked(seniority=places("entry"))
    assert junior.startswith('("Pastry Chef" OR "Chef Intern") AND (intern OR ')
    assert every == '("Pastry Chef")'  # "Chef" alone would match far too much


def test_indeed_also_asks_for_a_town_next_to_a_city_that_shares_its_states_name(settings):
    settings.jobspy.sites = ["indeed"]

    def asked(place):
        tasks, _ = JobSpyAdapter(settings).tasks([search(locations=places(place))])
        return [t.params["location"] for t in tasks]

    assert asked("Delhi NCR, India") == ["Delhi NCR, India", "Faridabad, India"]
    assert asked("Lyon, France") == ["Lyon, France"]


def test_linkedin_takes_more_pages_only_through_proxies(settings, scrape):
    calls, replies = scrape
    settings.jobspy.proxies = ["p1.test:80"]
    replies.append(frame([ROW]))
    adapter = JobSpyAdapter(settings)
    adapter.fetch(adapter.tasks([search()])[0][0])
    assert calls[0]["results_wanted"] > 10
    assert settings.delay_for("linkedin") > settings.delay_for("linkedin:pages")
    assert settings.delay_for("naukri:pages") == settings.discovery.delay_seconds


def test_block_is_detected_retried_on_next_proxy_and_credentials_hidden(settings, scrape):
    calls, replies = scrape
    settings.jobspy.proxies = ["user:secret@p1.test:80", "localhost"]
    blocked = {"linkedin": "status code 429 (blocked: use a proxy) user:secret@p1.test:80"}
    replies += [frame(errors=blocked), frame(errors=blocked)]
    adapter = JobSpyAdapter(settings)
    result = adapter.fetch(adapter.tasks([search()])[0][0])
    assert result.blocked and "secret" not in result.error
    assert [c["proxies"][0] for c in calls] == ["user:secret@p1.test:80", "localhost"]


def test_exceptions_become_errors(settings, scrape):
    scrape[1].append(ValueError("layout changed"))
    adapter = JobSpyAdapter(settings)
    result = adapter.fetch(adapter.tasks([search()])[0][0])
    assert "layout changed" in result.error and not result.blocked


# --- company boards --------------------------------------------------------------------


@pytest.fixture
def companies(settings):
    settings.companies_path.write_text(
        '[[company]]\nname = "Acme"\nats = "greenhouse"\nboard = "acme"\n'
        '[[company]]\nname = "Beta"\nats = "lever"\nboard = "beta"\nregion = "eu"\n',
        encoding="utf-8",
    )
    adapter = CompanyBoardAdapter(settings)
    return adapter, *adapter.tasks([])[0]


@respx.mock
def test_greenhouse(companies):
    adapter, task, _ = companies
    job = {
        "id": 7, "title": "Chef", "absolute_url": "https://gh.test/7",
        "location": {"name": "Oslo"}, "first_published": "2026-01-02T03:04:05-04:00",
        "content": "&lt;p&gt;Cook &amp;amp; serve&lt;/p&gt;"
        "&lt;ul&gt;&lt;li&gt;Knives&lt;/li&gt;&lt;/ul&gt;",
    }  # fmt: skip
    respx.get(host="boards-api.greenhouse.io").respond(json={"jobs": [job]})
    result = adapter.fetch(task)
    assert result.complete_board == "acme"
    assert result.jobs[0].external_id == "acme:7" and result.jobs[0].posted_at == date(2026, 1, 2)
    assert result.jobs[0].description == "Cook & serve\n\n- Knives"


@respx.mock
def test_lever(companies):
    adapter, _, task = companies
    job = {
        "id": "u1", "text": "Chef", "hostedUrl": "https://lv.test/u1", "createdAt": 1767312000000,
        "categories": {"commitment": "Full-time", "location": "Oslo"}, "workplaceType": "hybrid",
        "descriptionPlain": "Cook.", "lists": [{"text": "You have", "content": "<li>Knives"}],
        "salaryRange": {"min": 1, "max": 2, "currency": "EUR", "interval": "per-year-salary"},
    }  # fmt: skip
    respx.get(host="api.eu.lever.co").respond(json=[job])
    job = adapter.fetch(task).jobs[0]
    assert job.employment_types == ["full_time"] and job.work_mode == "hybrid"
    assert job.salary_period == "year" and "You have\n- Knives" in job.description


@respx.mock
def test_ashby(settings):
    settings.companies_path.write_text(
        '[[company]]\nname = "Acme"\nats = "ashby"\nboard = "acme"\n', encoding="utf-8"
    )
    adapter = CompanyBoardAdapter(settings)
    job = {
        "id": "u1", "title": "Chef", "jobUrl": "https://as.test/u1", "location": "Lyon",
        "address": {"postalAddress": {"addressCountry": "France"}}, "isRemote": False,
        "workplaceType": "OnSite", "employmentType": "FullTime", "descriptionPlain": "Cook.",
        "publishedAt": "2026-01-02T03:04:05+00:00", "secondaryLocations": [{"location": "Nice"}],
    }  # fmt: skip
    respx.get(host="api.ashbyhq.com").respond(json={"jobs": [job, job | {"isListed": False}]})
    [found] = adapter.fetch(adapter.tasks([])[0][0]).jobs
    assert found.locations == ["Lyon, France", "Nice"] and found.work_mode == "onsite"
    assert found.employment_types == ["full_time"] and found.posted_at == date(2026, 1, 2)


@respx.mock
@pytest.mark.parametrize(
    ("reply", "blocked"),
    [({"status_code": 404}, False), ({"status_code": 429}, True), ({"json": {"x": 1}}, False)],
)
def test_board_failures_never_report_a_complete_board(companies, reply, blocked):
    adapter, task, _ = companies
    respx.get(host="boards-api.greenhouse.io").respond(**reply)
    result = adapter.fetch(task)
    assert result.error and result.blocked is blocked and result.complete_board is None


def test_companies_file_errors(settings):
    assert CompanyBoardAdapter(settings).companies == []
    for bad in ("[[company", '[[company]]\nname = "A"\nats = "lever"\nboard = "../x"\n'):
        settings.companies_path.write_text(bad, encoding="utf-8")
        with pytest.raises(ConfigError):
            CompanyBoardAdapter(settings)


# --- details and helpers ---------------------------------------------------------------


@respx.mock
def test_detail_from_structured_data():
    data = {"@graph": [{"@type": "JobPosting", "description": "&lt;p&gt;Cook&lt;/p&gt;"}]}
    page = f'<script type="application/ld+json">{json.dumps(data)}</script>'
    respx.get("https://x.test/1").respond(html=page)
    respx.get("https://x.test/2").respond(999)
    assert fetch_detail("https://x.test/1").description == "Cook"
    assert fetch_detail("https://x.test/2").blocked
    assert parse_posting("<html></html>") is None
    linkedin = (
        '<div class="x show-more-less-html__markup y"><div>Cook</div><li>Knives</div><p>No</p>'
    )
    assert parse_posting(linkedin) == "Cook\n\n- Knives"


def test_text_helpers():
    assert employment_types("full_time internship") == ["internship", "full_time"]
    assert employment_types("International sales") == []
    assert html_to_text("<p>a&nbsp;b</p><script>x</script><li>c") == "a b\n\n- c"


@respx.mock
@pytest.mark.parametrize(
    ("page", "closed"),
    [
        ("<p>No longer accepting applications</p>", True),
        ("<p>Sorry, this position has been filled.</p>", True),
        ("<p>The job is no longer available.</p>", True),
        ("<p>We reply once the position has been filled.</p>", False),
        ("<script>var m = 'This job has expired';</script><p>Cook</p>", False),
        ("", False),
    ],
)
def test_a_page_that_says_the_job_closed(page, closed):
    html = f"<html><head><title>Chef</title></head><body>{page}</body></html>" if page else ""
    respx.get("https://x.test/1").respond(html=html)
    detail = fetch_detail("https://x.test/1")
    assert detail.closed == closed and detail.page_title == ("Chef" if page else "")


@respx.mock
def test_advert_links_cannot_reach_the_users_network():
    inside = respx.get("http://127.0.0.1/admin").respond(html="secret")
    assert fetch_detail("http://127.0.0.1/admin", public_only=True).error == "UnsupportedProtocol"
    assert not inside.called


@pytest.mark.parametrize(
    ("status", "data", "expected"),
    [
        (200, {"jobDetails": {"description": "<p>Cook</p>"}}, details.Detail("Cook")),
        (303, {"metaSearch": {"isExpiredJob": "1"}}, details.Detail(error="expired", closed=True)),
        (406, {}, details.Detail(error="HTTP 406", blocked=True)),
        (200, [], details.Detail(error="no description (HTTP 200)")),
    ],
)
def test_naukri_details(monkeypatch, status, data, expected):
    monkeypatch.setattr(details, "_naukri_reply", lambda *_: (status, data))
    assert details.naukri_detail("nk-1") == expected


def test_naukri_details_survive_a_change_in_jobspy(monkeypatch):
    def broken(*_):
        raise ImportError

    monkeypatch.setattr(details, "_naukri_reply", broken)
    assert details.naukri_detail("nk-1").error == "ImportError"


def test_internships_are_searched_only_in_their_own_places(settings):
    settings.jobspy.sites = ["glassdoor", "linkedin"]
    wish = search(
        roles=["Chef", "Chef Intern"],
        locations=places("Lyon, France"),
        places_by_type=[{"types": ["internship"], "values": ["Paris, France"]}],
    )
    tasks, _ = JobSpyAdapter(settings).tasks([wish])
    asked = {(t.source, t.params["term"], t.params["location"]) for t in tasks}
    assert {x[1:] for x in asked if x[0] == "glassdoor"} == {
        ("Chef", "Lyon, France"),
        ("Chef Intern", "Paris, France"),
    }
    # One LinkedIn query names every role, so it is asked in the places of both.
    assert {x[2] for x in asked if x[0] == "linkedin"} == {"Lyon, France", "Paris, France"}
