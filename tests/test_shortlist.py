import sqlite3
from datetime import date, timedelta

import numpy as np
import pytest
from sqlalchemy import select

from getajob.adapters.base import RawJob
from getajob.core import shortlist, tracker
from getajob.core.db import migrate
from getajob.core.jobs.models import Embedding, Job
from getajob.core.jobs.store import save_jobs
from getajob.core.match.review import JobReview, plain_text
from getajob.core.profile.schema import Profile
from getajob.core.profile.store import _write_yaml
from getajob.core.search.schema import JobSearch
from getajob.core.search.store import SearchError, save_search

ADVERT = (
    "Join our ward team. You need 1 year of experience and **wound care** skills. Pay on request."
)
PROFILE = {
    "basics": {"name": "Asha Rao", "email": "asha@example.com"},
    "skills": [{"id": "skill-wound-care", "name": "Wound care"}],
}


def raw(ext, **fields):
    base = {
        "title": "Staff Nurse", "company": f"Hospital {ext}", "locations": ["Leeds, UK"],
        "description": ADVERT, "posted_at": date.today(),
    }  # fmt: skip
    return RawJob(source="indeed", external_id=ext, url=f"https://x.test/{ext}", **base | fields)


@pytest.fixture
def ready(settings, monkeypatch):
    migrate(settings)
    monkeypatch.setattr(shortlist.embeddings, "_local_model", lambda _s: fake_embedder)
    wanted = {"locations": {"values": ["UK"]}, "seniority": {"values": ["entry"]}}
    base = {"name": "nursing", "request": "Nursing jobs in the UK", "roles": ["Staff Nurse"]}
    save_search(settings, JobSearch.model_validate(base | wanted))
    _write_yaml(settings.profile_path, Profile.model_validate(PROFILE))
    return settings


def fake_embedder(texts):
    return [np.array([len(t), 1.0]) for t in texts]


def store(settings, *raws):
    with shortlist.open_session(settings) as session:
        ids = [j.id for j in save_jobs(session, raws)]
        session.commit()
    return ids


def rating(value="strong", quote="wound care skills", ids=("skill-wound-care",), reason="Fits."):
    return {"rating": value, "reason": reason, "job_quote": quote, "profile_ids": list(ids)}


def review(job_id, **changes):
    base = {
        "job_id": job_id,
        "summary": "Ward nursing that uses your wound care skills.",
        "role": rating(quote="Staff Nurse"),
        "skills": rating(),
        "experience": rating(quote="1 year of experience"),
        "preferences": rating(quote="Leeds, UK"),
    }
    return JobReview.model_validate(base | changes)


def test_shortlist_leaves_out_what_does_not_fit(ready):
    store(
        ready,
        raw("1"),
        raw("2", title="Senior Staff Nurse"),
        raw("3", locations=["Paris, France"]),
        raw("4", title="Porter"),
    )
    found = shortlist.get_shortlist(ready)
    assert [j["company"] for j in found["jobs"]] == ["Hospital 1"]
    assert found["stored"] == 4 and found["waiting_for_review"] == 1
    assert found["jobs"][0]["urls"] and found["jobs"][0]["verdict"] == "not reviewed"


def test_review_round_trip(ready):
    [good, poor] = store(ready, raw("1"), raw("2"))
    queue = shortlist.review_queue(ready)
    assert {j["job_id"] for j in queue["jobs"]} == {good, poor}
    assert "email" not in queue["profile"]["basics"] and "**" not in queue["jobs"][0]["posting"]
    weak = {"rating": "weak", "reason": "Not it.", "job_quote": "Staff Nurse"}
    result = shortlist.save_reviews(ready, [review(good), review(poor, role=weak)])
    assert result["errors"] == []
    assert [r["verdict"] for r in result["saved"]] == ["apply", "skip"]
    found = shortlist.get_shortlist(ready)
    assert [j["id"] for j in found["jobs"]] == [good] and found["waiting_for_review"] == 0


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"skills": rating(quote="ten years of surgery")}, "not in the posting"),
        ({"skills": rating(ids=["skill-surgery"])}, "unknown profile ids"),
        ({"skills": rating(ids=[])}, "cite the profile_ids"),
        ({"skills": {"rating": "strong", "reason": "Yes."}}, "job_quote is required"),
        ({"summary": "Pays 45000 a year."}, "45000"),
        ({"summary": "A ward run by Bupa for adults."}, "Bupa"),
        ({"concerns": [{"text": "Asks for a fee.", "quote": "pay a deposit"}]}, "not in the post"),
    ],
)
def test_invented_reviews_are_rejected(ready, change, message):
    [job_id] = store(ready, raw("1"))
    result = shortlist.save_reviews(ready, [review(job_id, **change)])
    assert result["saved"] == [] and message in " ".join(result["errors"])


def test_verdict_is_held_back_by_doubts(ready):
    [job_id] = store(ready, raw("1"))
    unknown = {"rating": "unknown", "reason": "Not stated."}
    cases = {
        "maybe": {"concerns": [{"text": "Pay is hidden.", "quote": "Pay on request"}]},
        "apply": {"preferences": unknown},
    }
    for verdict, change in cases.items():
        [saved] = shortlist.save_reviews(ready, [review(job_id, **change)])["saved"]
        assert saved["verdict"] == verdict
    assert saved["confidence"] == "medium"


def test_review_expires_when_the_request_changes(ready):
    [job_id] = store(ready, raw("1"))
    shortlist.save_reviews(ready, [review(job_id)])
    changed = shortlist.load_searches(ready)[0].model_copy(update={"notes": "No nights"})
    save_search(ready, changed)
    assert shortlist.get_shortlist(ready)["waiting_for_review"] == 1


def test_tracking(ready):
    [job_id] = store(ready, raw("1"))
    today = date(2026, 1, 1)
    done = shortlist.update_application(ready, job_id, "applied", today=today)
    assert done["applied_on"] == "2026-01-01" and done["follow_up_on"] == "2026-01-08"
    assert shortlist.get_shortlist(ready)["jobs"] == []
    assert shortlist.list_applications(ready, today)["follow_up_due"] == []
    later = shortlist.list_applications(ready, today + timedelta(7))
    assert later["follow_up_due"] == [job_id]
    with shortlist.open_session(ready) as session:
        tracker.followed_up(session, job_id, 7, today + timedelta(7))
    assert shortlist.list_applications(ready, today + timedelta(8))["follow_up_due"] == []
    done = shortlist.update_application(ready, job_id, "rejected")
    assert "follow_up_on" not in done and done["applied_on"] == "2026-01-01"
    with pytest.raises(tracker.TrackerError):
        shortlist.update_application(ready, 999, "applied")


def test_undo_and_learning_from_decisions(ready):
    a, b, c = store(
        ready,
        raw("1", title="Staff Nurse, Nights"),
        raw("2", title="Staff Nurse, Nights"),
        raw("3", title="Staff Nurse, Children"),
    )

    def order():
        return [j["id"] for j in shortlist.get_shortlist(ready)["jobs"]]

    assert order() == [a, b, c]
    shortlist.update_application(ready, a, "not_interested", reason="role", shown_rank=1)
    assert order() == [c, b]
    shortlist.update_application(ready, c, "saved", shown_rank=1)
    assert shortlist.list_applications(ready)["shortlist_quality"] == {"decided": 2, "kept": 1}
    with shortlist.open_session(ready) as session:
        tracker.clear(session, a)
        tracker.clear(session, c)
    assert order() == [a, b, c]


def test_prune_backs_up_and_keeps_what_the_user_touched(ready):
    good, bad, tracked = store(
        ready, raw("1"), raw("2", title="Sales Director"), raw("3", title="Chef")
    )
    shortlist.update_application(ready, tracked, "saved")
    assert shortlist.prune(ready)["unrelated"] == 1
    report = shortlist.prune(ready, apply=True)
    assert report["removed"]
    with shortlist.open_session(ready) as session:
        assert set(session.scalars(select(Job.id))) == {good, tracked}
    copy = sqlite3.connect(report["backup"])
    assert copy.execute("select count(*) from jobs").fetchone()[0] == 3
    copy.close()


def test_prune_needs_a_search(settings):
    migrate(settings)
    with pytest.raises(SearchError):
        shortlist.prune(settings, apply=True)


def test_similarity_is_cached_and_optional(ready):
    store(ready, raw("1"), raw("2", description="Short."))
    assert shortlist.refresh(ready) == 3  # two jobs and the candidate
    assert shortlist.refresh(ready) == 0
    with shortlist.open_session(ready) as session:
        assert len(session.scalars(select(Embedding)).all()) == 3

    def offline(texts):
        raise OSError("no network")

    store(ready, raw("3", description="Another advert."))
    assert shortlist.refresh(ready, offline) == 0
    assert len(shortlist.get_shortlist(ready)["jobs"]) == 3


def test_markdown_marks_are_removed_but_content_is_kept():
    text = "### Role\n\\*\\*C# and snake\\_case\\*\\*\n* first\n---\n**end**"
    assert plain_text(text) == "Role\nC# and snake_case\n- first\n\nend"
