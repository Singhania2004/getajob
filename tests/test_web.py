from datetime import timedelta

import pytest
from sqlalchemy import select
from starlette.testclient import TestClient

from getajob.core import shortlist
from getajob.core.db import migrate
from getajob.core.jobs.models import Job, JobPosting, SourceRun, utcnow
from getajob.web import app as web
from test_shortlist import raw, read, ready, review, store  # noqa: F401


@pytest.fixture
def client(ready):  # noqa: F811
    with TestClient(web.create_app(ready), base_url="http://127.0.0.1:8765") as c:
        yield c


def test_empty_start_says_what_to_do(settings):
    migrate(settings)
    with TestClient(web.create_app(settings), base_url="http://127.0.0.1:8765") as c:
        assert "Build my profile" in c.get("/").text


def test_today_shows_reasons_and_the_link(client, ready):  # noqa: F811
    [job_id] = store(ready, raw("1"))
    shortlist.save_reviews(ready, [review(job_id)])
    page = client.get("/").text
    assert "Worth applying" in page and 'href="https://x.test/1"' in page
    assert "Pay not stated" in page
    detail = client.get(f"/job/{job_id}").text
    assert "1 year of experience" in detail and "Score 100 of 100" in detail


def test_waiting_explains_the_quick_read(client, ready):  # noqa: F811
    [job_id] = store(ready, raw("1"))
    assert (
        "Hospital 1" not in client.get("/").text and "Jobs not read yet: 1" in client.get("/").text
    )
    shortlist.save_quick_reads(ready, [read(job_id, 4)])
    page = client.get("/?view=waiting").text
    assert "fit 4 of 5: Ward nursing." in page and "Promising" in page


def test_every_job_is_in_one_group_with_its_reason(client, ready):  # noqa: F811
    good, weak, _ = store(ready, raw("1"), raw("2"), raw("3"))
    shortlist.save_reviews(ready, [review(good)])
    shortlist.save_quick_reads(ready, [read(weak, 1)])
    page = client.get("/?view=all").text
    for label, n in (("All", 3), ("Worth a look", 1), ("Weak match", 1), ("Not read yet", 1)):
        assert f"{label} <b>{n}</b>" in page
    shown = client.get("/?view=all&show=weak").text
    assert "Hospital 2" in shown and "Hospital 1" not in shown and "Ward nursing." in shown
    assert "Make my resume" in shown


def test_the_browser_never_keeps_an_old_script(client):
    page = client.get("/")
    assert "/static/page.js?v=" in page.text
    assert client.get("/static/page.js").headers["cache-control"] == "no-cache"


def test_decisions_move_jobs_between_lists(client, ready):  # noqa: F811
    [job_id] = store(ready, raw("1"))
    url = f"/job/{job_id}/status"
    assert "Moved to saved" in client.post(url, data={"status": "saved", "rank": "1"}).text
    assert "Hospital 1" in client.get("/?view=saved").text
    client.post(url, data={"status": "applied"})
    assert "Hospital 1" in client.get("/?view=applied").text
    client.post(url, data={"status": "applied", "note": "Spoke to Sam"})
    assert "Spoke to Sam" in client.get(f"/job/{job_id}").text
    client.post(url, data={"status": "undo"})
    assert "Hospital 1" in client.get("/?view=waiting").text
    assert "Unknown status" in client.post(url, data={"status": "nonsense"}).text


def test_hostile_adverts_are_harmless(client, ready):  # noqa: F811
    evil = "<script>alert(1)</script>"
    [job_id] = store(ready, raw("1", company=evil, description=evil))
    with shortlist.open_session(ready) as session:
        session.scalars(select(JobPosting)).one().url = "javascript:alert(1)"
        session.commit()
    for path in ("/", "/?view=waiting", f"/job/{job_id}", "/?view=all"):
        reply = client.get(path)
        assert evil not in reply.text and "javascript:" not in reply.text
        assert "script-src 'self'" in reply.headers["content-security-policy"]


def test_other_websites_cannot_make_changes(client, ready):  # noqa: F811
    [job_id] = store(ready, raw("1"))
    url = f"/job/{job_id}/status"
    for headers in ({"origin": "https://evil.test"}, {"sec-fetch-site": "cross-site"}):
        assert client.post(url, data={"status": "saved"}, headers=headers).status_code == 403
    assert client.get("/", headers={"host": "evil.test"}).status_code == 400
    away = client.post(url, data={"status": "saved", "next": "//evil.test"}, follow_redirects=False)
    assert away.headers["location"].startswith("/?")


def test_search_button_is_limited(client, ready, monkeypatch):  # noqa: F811
    calls = []
    report = {"new_jobs": 0, "sources": {}}
    monkeypatch.setattr(web.service, "discover", lambda s: calls.append(1) or report)
    with shortlist.open_session(ready) as session:
        session.add(SourceRun(source="x", task_key="k", status="ok"))
        session.commit()
    assert "within the last hour" in client.post("/search").text and calls == []


def test_all_jobs_search_paging_and_bad_input(client, ready):  # noqa: F811
    store(ready, *(raw(str(i)) for i in range(35)), raw("x", title="Porter"))
    assert "Page 1 of 2" in client.get("/?view=all").text
    assert "Porter" in client.get("/?view=all&q=porter").text
    assert client.get("/?view=all&page=zzz").status_code == 200
    assert client.get("/job/99999").status_code == 404


def test_broken_searches_file_is_explained(client, ready):  # noqa: F811
    ready.searches_path.write_text("- name: x\n", encoding="utf-8")
    reply = client.get("/")
    assert reply.status_code == 500 and "searches.yaml" in reply.text


def test_filters_are_applied_and_remembered(client, ready):  # noqa: F811
    store(ready, raw("1"), raw("2", locations=["London, UK"]))
    page = client.get("/", params={"view": "all", "f": "1", "where": "Leeds, UK"}).text
    assert "Hospital 1" in page and "Hospital 2" not in page and "1 jobs hidden" in page
    assert "Hospital 2" not in client.get("/?view=waiting").text
    assert "Hospital 2" in client.get("/?view=waiting&f=1").text
    assert "Hospital 2" in client.get("/?view=waiting").text
    odd = {"view": "all", "f": "1", "where": "<b>x", "days": "abc", "mode": "x"}
    assert "<b>x" not in client.get("/", params=odd).text


def test_new_jobs_are_labelled_and_can_be_filtered(client, ready, monkeypatch):  # noqa: F811
    old, _ = store(ready, raw("1"), raw("2"))
    since = utcnow() - timedelta(hours=1)
    with shortlist.open_session(ready) as session:
        session.get(Job, old).first_seen = since - timedelta(days=2)
        session.commit()
    monkeypatch.setattr(shortlist, "last_search_start", lambda _s: since)
    page = client.get("/?view=waiting").text
    assert page.count('class="tag new"') == 1
    page = client.get("/?view=waiting&f=1&new=1").text
    assert "Hospital 2" in page and "Hospital 1" not in page
