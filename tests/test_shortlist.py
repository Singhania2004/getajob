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
from getajob.core.match.quick import QuickRead, extract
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


def read(job_id, fit=5, **fields):
    return QuickRead(job_id=job_id, fit=fit, reason="Ward nursing.", **fields)


def approve(settings, *ids):
    result = shortlist.save_reviews(settings, [review(i) for i in ids])
    assert result["errors"] == []


def stages(settings):
    return shortlist.get_shortlist(settings)["progress"]


def test_rules_drop_only_clear_mismatches(ready):
    store(
        ready,
        raw("1"),
        raw("2", title="Senior Staff Nurse"),
        raw("3", locations=["Paris, France"]),
        raw("4", title="Porter"),  # nothing in it is about nursing
        raw("5", description=None),
        raw("6", title="Porter", description=ADVERT + " You will help our nurses."),
    )
    found = shortlist.get_shortlist(ready)
    assert found["jobs"] == []  # nothing has been read yet
    p = found["progress"]
    assert (p["to_read"], p["ruled_out"], p["no_description"]) == (2, 3, 1)


def test_three_passes(ready):
    porter = raw("3", title="Porter", description=ADVERT + " You will help our nurses.")
    good, poor, other = store(ready, raw("1"), raw("2"), porter)
    queue = shortlist.quick_read_queue(ready, limit=2)
    assert len(queue["jobs"]) == 2 and queue["left_after_these"] == 1
    assert "Wound care" in queue["candidate"] and "asha@example.com" not in queue["candidate"]
    assert shortlist.review_queue(ready)["waiting_for_quick_read"] == 3

    saved = shortlist.save_quick_reads(ready, [read(good), read(poor, 3), read(other, 1)])
    assert saved == {"saved": 3, "promising": 2, "errors": []}
    assert shortlist.quick_read_queue(ready)["jobs"] == []
    queue = shortlist.review_queue(ready)
    assert [j["job_id"] for j in queue["jobs"]] == [good, poor]
    assert "email" not in queue["profile"]["basics"] and "**" not in queue["jobs"][0]["posting"]

    weak = {"rating": "weak", "reason": "Not it.", "job_quote": "Staff Nurse"}
    result = shortlist.save_reviews(ready, [review(good), review(poor, role=weak)])
    assert [r["verdict"] for r in result["saved"]] == ["apply", "skip"]
    found = shortlist.get_shortlist(ready)
    assert [j["id"] for j in found["jobs"]] == [good] and found["jobs"][0]["urls"]
    assert found["progress"]["waiting_for_full_review"] == 0
    assert found["progress"]["set_aside"] == 1


def test_only_the_best_get_a_full_review(ready):
    ready.shortlist.full_reviews = 2
    ids = store(ready, *(raw(str(i)) for i in range(4)))
    shortlist.save_quick_reads(
        ready, [read(i, fit) for i, fit in zip(ids, (3, 5, 4, 3), strict=True)]
    )
    assert [j["job_id"] for j in shortlist.review_queue(ready)["jobs"]] == [ids[1], ids[2]]
    approve(ready, ids[1])
    assert [j["job_id"] for j in shortlist.review_queue(ready)["jobs"]] == [ids[2]]


def test_unmet_needs_change_the_order_but_never_drop_a_job(ready):
    need = {"need": "One year of experience", "quote": "1 year of experience"}
    assert read(1, 3, unmet=[need]).promoted and not read(1, 2).promoted
    assert read(1, 5, unmet=[need]).points == 4
    assert read(1, 1, unclear=True).promoted


@pytest.mark.parametrize(
    "unmet",
    [
        {"need": "Surgery", "quote": "ten years of surgery"},
        {"need": "A BLS card from Kaplan", "quote": "wound care"},
    ],
)
def test_invented_quick_reads_are_rejected(ready, unmet):
    [job_id] = store(ready, raw("1"))
    result = shortlist.save_quick_reads(ready, [read(job_id, unmet=[unmet])])
    assert result["saved"] == 0 and result["errors"]
    invented = QuickRead(job_id=job_id, fit=4, reason="Pays 90000 at Bupa.")
    assert shortlist.save_quick_reads(ready, [invented])["saved"] == 1
    with shortlist.open_session(ready) as session:
        [entry] = shortlist.load_entries(ready, session)[0]
    assert entry.read.fit == 4 and "Bupa" not in entry.read.reason


def test_extract_is_short_and_keeps_requirements():
    filler = "\n".join(f"We enjoy lunch together, story {i}." for i in range(300))
    needs = "You must hold a nursing licence.\nMinimum 2 years on a ward.\nSalary: 30000"
    text = extract(Job(title="Nurse", company="A", locations=[], employment_types=[],
                       description=f"{filler}\n{needs}"))  # fmt: skip
    assert "licence" in text and "Minimum 2 years" in text and len(text) <= 1600


def test_another_site_adding_a_place_keeps_the_review(ready):
    [job_id] = store(ready, raw("1"))
    shortlist.save_quick_reads(ready, [read(job_id)])
    approve(ready, job_id)
    again = raw("1").model_copy(update={"source": "naukri", "locations": ["Leeds", "York, UK"]})
    assert store(ready, again) == []
    found = shortlist.get_shortlist(ready)
    assert len(found["jobs"][0]["locations"]) == 3 and found["jobs"][0]["verdict"] == "apply"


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
        "apply": {"skills": unknown},
    }
    for verdict, change in cases.items():
        [saved] = shortlist.save_reviews(ready, [review(job_id, **change)])["saved"]
        assert saved["verdict"] == verdict
    assert saved["confidence"] == "medium"


def test_only_a_change_of_aim_needs_new_reading(ready):
    [job_id] = store(ready, raw("1"))
    shortlist.save_quick_reads(ready, [read(job_id)])
    approve(ready, job_id)
    search = shortlist.load_searches(ready)[0]
    rules = {
        "locations": {"values": ["London, UK"]},
        "exclude_keywords": ["night"],
        "salary": {"minimum": 30000, "currency": "GBP", "period": "year", "strength": "must"},
    }
    moved = JobSearch.model_validate(search.model_dump() | rules)
    assert shortlist.change_search(ready, moved)["readings"] == {"kept": 1, "to_repeat": 0}
    assert stages(ready)["ruled_out"] == 1  # the free rules did notice the new place
    assert shortlist.change_search(ready, search)["readings"]["kept"] == 1
    assert len(shortlist.get_shortlist(ready)["jobs"]) == 1
    aimed = JobSearch.model_validate(search.model_dump() | {"roles": ["Hospital Porter"]})
    assert shortlist.change_search(ready, aimed)["readings"] == {"kept": 0, "to_repeat": 1}


def test_places_narrow_every_queue(ready):
    here, close, away, remote = store(
        ready,
        raw("1"),
        raw("2", locations=["Bradford, UK"]),
        raw("3", locations=["London, UK"]),
        raw("4", locations=["UK"], description=f"{ADVERT}\n**Work Mode:** Remote"),
    )

    def found(*where):
        jobs = shortlist.quick_read_queue(ready, where=list(where))["jobs"]
        return {j["job_id"] for j in jobs}

    assert found("Leeds, UK") == {here, close}
    assert found("only:Leeds, UK") == {here}
    assert found("remote", "only:Leeds, UK") == {here, remote}
    ids = [here, close, away, remote]
    assert found() == set(ids)
    ready.shortlist.full_reviews = 1
    shortlist.save_quick_reads(ready, [read(i) for i in ids])
    queue = shortlist.review_queue(ready, where=["London, UK"])
    assert [j["job_id"] for j in queue["jobs"]] == [away]
    approve(ready, *ids)
    kept = shortlist.get_shortlist(ready, where=["remote"])["jobs"]
    assert [j["id"] for j in kept] == [remote]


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
    approve(ready, a, b, c)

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
    assert stages(ready)["to_read"] == 3


def test_markdown_marks_are_removed_but_content_is_kept():
    text = "### Role\n\\*\\*C# and snake\\_case\\*\\*\n* first\n---\n**end**"
    assert plain_text(text) == "Role\nC# and snake_case\n- first\n\nend"
