from datetime import date

import pymupdf
import pytest
from docx import Document
from starlette.testclient import TestClient

from getajob.core.apply import service
from getajob.core.apply.draft import Draft, check_draft
from getajob.core.profile.schema import Profile
from getajob.core.profile.store import _write_yaml
from getajob.web import app as web
from test_shortlist import raw, ready, store  # noqa: F401

ADVERT = """Join our ward team.
You will plan discharge with families using the MediTrack system.
Requirements: wound care and venepuncture."""
PROFILE = {
    "basics": {"name": "Asha Rao", "email": "asha@example.com"},
    "skills": [
        {"id": "skill-wound", "name": "Wound care", "category": "Clinical"},
        {"id": "skill-excel", "name": "Excel", "category": "Office"},
    ],
    "experience": [
        {
            "id": "exp-ward", "title": "Student Nurse", "company": "City Hospital",
            "start": "Jan 2025", "end": "Jun 2025",
            "bullets": [
                {"id": "b-dress", "text": "Changed dressings for 12 patients a day on the ward"},
                {"id": "b-chart", "text": "Helped keep charts for 30 beds"},
            ],
        }
    ],
    "projects": [
        {"id": "proj-app", "name": "Rota App", "summary": "A rota planner", "tech": ["Python"],
         "bullets": [{"id": "b-rota", "text": "Built a rota planner in Python"}]},
        {"id": "proj-old", "name": "Old Blog"},
    ],
    "education": [{"id": "edu", "institution": "Leeds College", "degree": "BSc Nursing"}],
}  # fmt: skip


def draft(job_id=1, **changes):
    base = {
        "job_id": job_id,
        "skills": ["skill-wound"],
        "experience": [{"id": "exp-ward", "lines": [
            {"id": "b-dress", "text": "Changed ward dressings for 12 patients each day"}]}],
        "projects": [{"id": "proj-app"}],
        "letter": [
            {"text": "You plan discharge with families, which is why this ward appeals to me.",
             "job_quote": "plan discharge with families"},
            {"text": "At City Hospital I changed dressings for 12 patients a day.",
             "profile_ids": ["b-dress"]},
        ],
        "message": [{"text": "I am a student nurse who has changed dressings on a busy ward.",
                     "profile_ids": ["exp-ward"]}],
        "prep": [{"question": "How do you plan a discharge?", "job_quote": "plan discharge",
                  "answer_from": {"text": "Your ward work.", "profile_ids": ["exp-ward"]}}],
    }  # fmt: skip
    return Draft.model_validate(base | changes)


@pytest.fixture
def job_id(ready):  # noqa: F811
    _write_yaml(ready.profile_path, Profile.model_validate(PROFILE))
    [found] = store(ready, raw("1", description=ADVERT, posted_at=date.today()))
    return found


def line(text):
    return {"experience": [{"id": "exp-ward", "lines": [{"id": "b-dress", "text": text}]}]}


def says(text, ids=("exp-ward",)):
    good = {"text": "This ward appeals to me."}
    return {"letter": [good, {"text": text, "profile_ids": list(ids)}]}


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        (line("Led the ward dressings team for 12 patients"), "'led'"),
        (line("Changed dressings with venepuncture for 12 patients"), "'venepuncture'"),
        (line("Changed dressings for 30 patients a day"), "'30'"),
        ({"skills": ["skill-venepuncture"]}, "unknown ids"),
        ({"projects": [{"id": "proj-app", "lines": [{"id": "b-dress"}]}]}, "not one of its"),
        ({"projects": [{"id": "proj-made-up"}]}, "unknown id"),
        (says("I used MediTrack every day."), "MediTrack"),
        (says("I used meditrack every day."), "meditrack"),
        (says("I bring extensive ward work."), "extensive"),
        (says("I cared for 45 patients."), "45"),
        (says("I worked at Leeds General."), "General"),
        (says("I have experience with venepuncture.", ()), "cites no profile_ids"),
        (says("I would love to join [Company]."), "placeholder"),
        (says("I changed dressings.", ("exp-fake",)), "unknown profile ids"),
        ({"letter": [{"text": "Hello."}, {"text": "Good.", "job_quote": "free lunch"}]}, "quote"),
    ],
)
def test_invented_drafts_are_rejected(ready, job_id, change, problem):  # noqa: F811
    result = service.save_draft(ready, draft(job_id, **change))
    assert result["saved"] is False
    assert problem in " ".join(result["errors"])
    assert service.view(ready, job_id) is None


def test_reviewed_gaps_cannot_be_claimed(ready, job_id):  # noqa: F811
    with service.shortlist.open_session(ready) as session:
        job, profile = service._needed(ready, session, job_id)
        text = {"letter": says("On the ward I did phlebotomy.")["letter"]}
        assert check_draft(draft(job_id, **text), job, profile) == []
        [error] = check_draft(draft(job_id, **text), job, profile, ["Phlebotomy practice"])
    assert "phlebotomy" in error


def test_context_holds_what_is_needed_without_contact_details(ready, job_id):  # noqa: F811
    context = service.draft_context(ready, job_id)
    assert "MediTrack" in context["advert"]
    assert "asha@example.com" not in str(context)
    with pytest.raises(service.ApplyError):
        service.draft_context(ready, 999)


def test_approval_makes_the_files(ready, job_id):  # noqa: F811
    assert service.save_draft(ready, draft(job_id))["saved"] is True
    seen = service.view(ready, job_id)
    assert seen["changes"]["lines_left_out"] == ["Helped keep charts for 30 beds"]
    assert seen["changes"]["projects_left_out"] == ["Old Blog"]
    assert seen["changes"]["skills_left_out"] == ["Excel"]
    assert service.approved_file(ready, job_id, "resume.pdf") is None  # not approved yet

    result = service.approve(ready, job_id, set(), seen["letter"] + "\n\nPS: edited", "Hi")
    assert result["pages"] == 1
    path, name = service.approved_file(ready, job_id, "resume.pdf")
    text = " ".join("".join(page.get_text() for page in pymupdf.open(path)).split())
    for part in ("Asha Rao", "each day", "City Hospital", "Rota App", "BSc Nursing", "Wound care"):
        assert part in text
    assert "Excel" not in text and name == "Asha Rao - Resume.pdf"
    word = "\n".join(p.text for p in Document(path.with_name("letter.docx")).paragraphs)
    assert "PS: edited" in word and "Dear hiring team at Hospital 1" in word


def test_own_wording_can_be_kept(ready, job_id):  # noqa: F811
    service.save_draft(ready, draft(job_id))
    service.approve(ready, job_id, {"b-dress"}, "Hello", "Hi")
    path, _ = service.approved_file(ready, job_id, "resume.docx")
    text = "\n".join(p.text for p in Document(path).paragraphs)
    assert "Changed dressings for 12 patients a day on the ward" in text


def test_page_approves_and_serves_only_known_files(ready, job_id):  # noqa: F811
    service.save_draft(ready, draft(job_id))
    with TestClient(web.create_app(ready), base_url="http://127.0.0.1:8765") as client:
        url = f"/job/{job_id}"
        assert "See your application" in client.get(url).text
        assert "Untick a line" in client.get(f"{url}/application").text
        assert client.get(f"{url}/file/resume.pdf").status_code == 404
        form = {"line": "b-dress", "letter": "Hello", "message": "Hi"}
        page = client.post(f"{url}/application", data=form).text
        assert "Your files" in page
        reply = client.get(f"{url}/file/resume.pdf")
        assert reply.content.startswith(b"%PDF")
        assert client.get(f"{url}/file/..%2f..%2fgetajob.db").status_code == 404
        evil = {"origin": "https://evil.test"}
        assert client.post(f"{url}/application", data=form, headers=evil).status_code == 403


def test_a_changed_profile_makes_the_draft_outdated(ready, job_id):  # noqa: F811
    service.save_draft(ready, draft(job_id))
    changed = PROFILE | {"projects": []}
    _write_yaml(ready.profile_path, Profile.model_validate(changed))
    assert service.view(ready, job_id)["outdated"] is True
    with pytest.raises(service.ApplyError):
        service.approve(ready, job_id, set(), "Hello", "Hi")
