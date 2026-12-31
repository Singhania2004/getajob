"""Employers' own career sites. Replies are shaped like real ones; people and jobs are made up."""

import json
from datetime import date, datetime, timedelta

import pytest
import respx

from getajob.adapters.career_sites import CareerSiteAdapter, search_terms
from getajob.config import ConfigError
from getajob.core.match.fit import plausible
from getajob.core.search.schema import JobSearch

TODAY = date.today()
OLD = TODAY - timedelta(days=60)


def wish(**fields):
    base = {
        "id": "s", "name": "s", "request": "r", "roles": ["Pastry Chef"],
        "locations": {"values": ["Lyon, France"]}, "seniority": {"values": ["entry"]},
    }  # fmt: skip
    return JobSearch.model_validate(base | fields)


def ask(settings, ats, board, extra="", search=None):
    settings.companies_path.write_text(
        f'[[company]]\nname = "Acme"\nats = "{ats}"\nboard = "{board}"\n{extra}', encoding="utf-8"
    )
    adapter = CareerSiteAdapter(settings)
    adapter.pause = 0
    return adapter, adapter.tasks([search or wish()])[0][0]


def stamp(day):
    return int(datetime(day.year, day.month, day.day, 12).timestamp())


def eightfold(*jobs):
    fields = ("id", "name", "locations", "postedTs")
    rows = [dict(zip(fields, j, strict=True), positionUrl=f"/careers/job/{j[0]}") for j in jobs]
    return {"data": {"positions": rows}}


@respx.mock
def test_only_recent_and_fitting_jobs_are_opened(settings):
    adapter, task = ask(settings, "eightfold", "jobs.acme.test", 'site = "acme.test"\n')
    search = respx.get("https://jobs.acme.test/api/pcsx/search").respond(
        json=eightfold(
            (1, "Pastry Chef", ["Lyon, France"], stamp(TODAY)),
            (2, "Senior Pastry Chef", ["Lyon, France"], stamp(TODAY)),
            (3, "Pastry Chef", ["Lyon, France"], stamp(OLD)),
            (4, "Tax Clerk", ["Lyon, France"], stamp(TODAY)),
            (5, "Pastry Chef", ["Oslo, Norway"], stamp(TODAY)),
            (6, "Pastry Chef", ["Lyon, France"], stamp(TODAY - timedelta(days=14))),
            (7, "Pastry Chef", ["Lyon, France"], stamp(TODAY - timedelta(days=17))),
        )
    )
    detail = respx.get("https://jobs.acme.test/api/pcsx/position_details").respond(
        json={"data": {"jobDescription": "<p>Bake</p>"}}
    )
    adapter.known = {"jobs.acme.test:6"}
    result = adapter.fetch(task)
    assert [j.external_id[-1] for j in result.jobs] == ["1", "2", "6"]
    assert [j.description for j in result.jobs] == ["Bake", None, None]
    assert detail.call_count == 1
    assert search.calls[0].request.url.params["location"] == "Lyon, France"


@respx.mock
def test_a_refusal_is_reported_and_keeps_what_was_found(settings):
    adapter, task = ask(settings, "eightfold", "jobs.acme.test", 'site = "acme.test"\n')
    respx.get("https://jobs.acme.test/api/pcsx/search").respond(
        json=eightfold(*[(n, "Pastry Chef", ["Lyon, France"], stamp(TODAY)) for n in (1, 2)])
    )
    detail = respx.get("https://jobs.acme.test/api/pcsx/position_details").respond(429)
    result = adapter.fetch(task)
    assert result.blocked and len(result.jobs) == 2 and detail.call_count == 1
    respx.get("https://jobs.acme.test/api/pcsx/search").respond(json={"moved": True})
    result = adapter.fetch(task)
    assert result.error and not result.blocked


@respx.mock
def test_phenom(settings):
    adapter, task = ask(settings, "phenom", "careers.acme.test")
    job = {"jobSeqNo": "A1", "title": "Pastry Chef", "multi_location": ["Lyon, France"],
           "type": "Full time", "RemoteType": "Hybrid",
           "postedDate": f"{TODAY}T00:00:00"}  # fmt: skip
    route = respx.post("https://careers.acme.test/widgets")
    route.side_effect = [
        respx.MockResponse(json={"refineSearch": {"data": {"jobs": [job]}}}),
        respx.MockResponse(json={"jobDetail": {"data": {"job": {"description": "<p>Bake"}}}}),
    ]
    found = adapter.fetch(task).jobs[0]
    assert (found.description, found.work_mode, found.posted_at) == ("Bake", "hybrid", TODAY)
    asked = json.loads(route.calls[0].request.content)
    assert asked["selected_fields"] == {"country": ["France"]}


@respx.mock
def test_oracle_looks_up_the_country_and_never_searches_the_whole_world(settings):
    adapter, task = ask(settings, "oracle", "acme.test", 'site = "CX_1"\nsite_path = "jobs"\n')
    row = {"Id": "7", "Title": "Pastry Chef", "PrimaryLocation": "Lyon, France",
           "PostedDate": str(TODAY)}  # fmt: skip
    path = "https://acme.test/hcmRestApi/resources/latest/recruitingCEJobRequisition"
    route = respx.get(f"{path}s").respond(
        json={
            "items": [{"locationsFacet": [{"Id": 5, "Name": "France"}], "requisitionList": [row]}]
        }  # fmt: skip
    )
    respx.get(f"{path}Details").respond(json={"items": [{"ExternalDescriptionStr": "Bake"}]})
    job = adapter.fetch(task).jobs[0]
    assert job.description == "Bake" and job.url.endswith("/sites/jobs/job/7")
    assert "selectedLocationsFacet=5" in route.calls[1].request.url.params["finder"]
    route.respond(json={"items": [{"locationsFacet": [], "requisitionList": [row]}]})
    assert adapter.fetch(task).jobs == []


@respx.mock
def test_amazon_and_google(settings):
    adapter, task = ask(settings, "amazon", "acme.test")
    job = {"id_icims": "9", "title": "Pastry Chef", "job_path": "/en/jobs/9", "location": "x",
           "normalized_location": "Lyon, Rhone, FRA", "posted_date": f"{TODAY:%B %d, %Y}",
           "description": "Bake", "basic_qualifications": "Patience"}  # fmt: skip
    route = respx.get("https://acme.test/en/search.json").respond(json={"jobs": [job]})
    found = adapter.fetch(task).jobs[0]
    assert "Basic qualifications\nPatience" in found.description and found.posted_at == TODAY
    assert route.calls[0].request.url.params["industry_experience[]"] == "less_than_1_year"

    adapter, task = ask(settings, "google", "acme.test")
    row = ["8", "Pastry Chef", "", [None, "Bake"], [None, "Patience"], *[None] * 4,
           [["Lyon, France"]], [None, "About"], None, [stamp(TODAY)]]  # fmt: skip
    page = f"AF_initDataCallback({{key: 'ds:1', hash: '2', data:{json.dumps([[row]])}, sideChannel"
    results = respx.get("https://acme.test/about/careers/applications/jobs/results/")
    results.respond(text=page)
    assert adapter.fetch(task).jobs[0].description == "About\nBake\nPatience"
    results.respond(text="<html>new layout</html>")
    assert "has changed" in adapter.fetch(task).error


def test_each_employer_has_its_own_cooldown_and_needs_its_site(settings):
    _, task = ask(settings, "phenom", "careers.acme.test")
    assert task.source == "phenom:careers.acme.test"[:32]
    with pytest.raises(ConfigError, match="needs `site`"):
        ask(settings, "oracle", "acme.test")


def test_search_terms_cover_the_most_different_work():
    roles = ["AI Engineer", "ML Engineer", "Data Scientist", "Associate Data Scientist"]
    assert search_terms([*roles, "AI Intern"]) == ["AI Engineer", "Data Scientist", "ML Engineer"]
    assert search_terms(["Nurse"]) == ["Nurse"]


def test_a_shared_job_word_is_not_the_same_work():
    def fits(title, role):
        return plausible(title, ["Lyon, France"], None, [wish(roles=[role])])

    assert not fits("Hardware Engineer", "AI Engineer")
    assert fits("AI Platform Engineer", "AI Engineer")
    assert fits("Charge Nurse", "Staff Nurse")


@respx.mock
def test_smartrecruiters_asks_by_role_only_when_the_list_is_too_long(settings):
    adapter, task = ask(settings, "smartrecruiters", "Acme")
    place = {"fullLocation": "Lyon, France", "remote": False, "hybrid": True}
    row = {"id": "3", "name": "Pastry Chef", "location": place, "releasedDate": f"{TODAY}T08:00"}
    url = "https://api.smartrecruiters.com/v1/companies/Acme/postings"
    respx.get(f"{url}/3").respond(
        json={"jobAd": {"sections": {"jobDescription": {"text": "<p>Bake</p>"}}}}
    )
    route = respx.get(url).respond(json={"totalFound": 1, "content": [row]})
    [job] = adapter.fetch(task).jobs
    assert (job.description, job.work_mode) == ("Bake", "hybrid") and route.call_count == 1
    assert route.calls[0].request.url.params["country"] == "fr"
    route.respond(json={"totalFound": 900, "content": [row]})
    assert len(adapter.fetch(task).jobs) == 1
    assert route.calls[-1].request.url.params["q"] == "Pastry Chef"
