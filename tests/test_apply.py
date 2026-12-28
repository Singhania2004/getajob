from datetime import date

import pymupdf
import pytest
from docx import Document
from starlette.testclient import TestClient

from getajob.core import shortlist
from getajob.core.apply import render, service
from getajob.core.apply.draft import Draft, check_draft
from getajob.core.profile.schema import Fact, Profile
from getajob.core.profile.store import _write_yaml, load_profile
from getajob.web import app as web
from test_shortlist import raw, read, ready, store  # noqa: F401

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
        "needs": [
            {"need": "wound care", "job_quote": "wound care", "profile_ids": ["skill-wound"]},
            {"need": "venepuncture", "job_quote": "venepuncture",
             "question": "Have you taken blood samples?"},
        ],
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


def test_saving_makes_checked_files_at_once(ready, job_id):  # noqa: F811
    made = service.save_draft(ready, draft(job_id))
    assert made["saved"] and made["pages"] == 1 and made["problems"] == []
    assert made["shown"] == ["wound care"]
    assert made["ask_the_user"] == ["Have you taken blood samples?"]
    assert "Asha Rao - Resume.pdf" in made["files"]
    seen = service.view(ready, job_id)
    assert seen["changes"]["lines_left_out"] == ["Helped keep charts for 30 beds"]
    assert seen["changes"]["projects_left_out"] == ["Old Blog"]
    assert seen["changes"]["skills_left_out"] == ["Excel"]
    path = service.made_file(ready, job_id, "resume.pdf")
    text = " ".join("".join(page.get_text() for page in pymupdf.open(path)).split())
    for part in ("Asha Rao", "each day", "City Hospital", "Rota App", "BSc Nursing", "Wound care"):
        assert part in text
    assert "Excel" not in text

    service.remake(ready, job_id, set(), seen["letter"] + "\n\nPS: edited", "Hi")
    letter = service.made_file(ready, job_id, "letter.docx")
    word = "\n".join(p.text for p in Document(letter).paragraphs)
    assert "PS: edited" in word and "Dear hiring team at Hospital 1" in word


def test_own_wording_can_be_kept(ready, job_id):  # noqa: F811
    service.save_draft(ready, draft(job_id))
    service.remake(ready, job_id, {"b-dress"}, "Hello", "Hi")
    text = "\n".join(
        p.text for p in Document(service.made_file(ready, job_id, "resume.docx")).paragraphs
    )
    assert "Changed dressings for 12 patients a day on the ward" in text


def test_the_adverts_words_wait_for_the_user(ready, job_id):  # noqa: F811
    text = "Changed dressings and wound care for 12 patients a day"
    need = {"need": "wound care", "job_quote": "wound care", "profile_ids": ["b-dress"]}
    made = service.save_draft(ready, draft(job_id, needs=[need], **line(text)))
    assert made["lines_to_confirm"] == 1
    path = service.made_file(ready, job_id, "resume.docx")
    assert "wound care for" not in "\n".join(p.text for p in Document(path).paragraphs)
    service.remake(ready, job_id, set(), "Hello", "Hi")  # ticked
    assert "wound care for" in "\n".join(p.text for p in Document(path).paragraphs)


@pytest.mark.parametrize(
    ("need", "problem"),
    [
        ({"need": "wound care", "job_quote": "ten years"}, "quote is not in the advert"),
        ({"need": "wound care", "job_quote": "wound care"}, "add a question"),
        (
            {"need": "wound care", "job_quote": "wound care", "profile_ids": ["skill-x"]},
            "unknown profile ids",
        ),
    ],
)
def test_needs_are_checked(ready, job_id, need, problem):  # noqa: F811
    result = service.save_draft(ready, draft(job_id, needs=[need]))
    assert problem in " ".join(result["errors"])


def test_a_need_cannot_smuggle_in_a_tool(ready, job_id):  # noqa: F811
    need = {
        "need": "MediTrack system",
        "job_quote": "using the MediTrack system",
        "profile_ids": ["b-dress"],
    }
    text = "Changed dressings using the MediTrack system for 12 patients"
    result = service.save_draft(ready, draft(job_id, needs=[need], **line(text)))
    assert "meditrack" in " ".join(result["errors"])


def test_answers_reach_the_profile_without_new_readings(ready, job_id):  # noqa: F811
    shortlist.save_quick_reads(ready, [read(job_id)])
    fact = Fact(text="Phlebotomy", quote="Yes, I did Phlebotomy for a month")
    assert shortlist.add_answers(ready, [fact], ["Plastering"])["saved"]
    profile, _ = load_profile(ready)
    assert "Phlebotomy" in [s.name for s in profile.skills] and profile.lacks == ["Plastering"]
    with shortlist.open_session(ready) as session:
        assert all(e.read for e in shortlist.load_entries(ready, session)[0])
    invented = Fact(text="Surgery", quote="Yes, I did that")
    assert shortlist.add_answers(ready, [invented], [])["saved"] is False
    assert "plastering" in " ".join(
        service.save_draft(ready, draft(job_id, **says("I did plastering.")))["errors"]
    )


def test_a_long_resume_loses_its_least_relevant_lines(ready, job_id):  # noqa: F811
    words = "Planned the rota and checked every shift with the ward team before each week began "
    projects = [
        {"id": f"p{n}", "name": f"Project {n}",
         "bullets": [{"id": f"p{n}-b{m}", "text": f"{words * 2}{n} {m}"} for m in range(6)]}
        for n in range(5)
    ]  # fmt: skip
    _write_yaml(ready.profile_path, Profile.model_validate(PROFILE | {"projects": projects}))
    made = service.save_draft(ready, draft(job_id, projects=[{"id": p["id"]} for p in projects]))
    assert made["pages"] == 1 and made["lines_dropped_to_fit"] and made["problems"] == []
    text = pymupdf.open(service.made_file(ready, job_id, "resume.pdf"))[0].get_text()
    assert "Project 0" in text and "Student Nurse" in text


def test_problems_are_noticed(tmp_path):
    blocks = [render.Block("p", [render.Run("One")]), render.Block("p", [render.Run("Two")])]
    pdf, _ = render.make_pdf(blocks, 10, "T", "A")
    path = tmp_path / "x.pdf"
    path.write_bytes(pdf)
    assert render.problems(path, blocks) == []
    assert "out of order" in render.problems(path, blocks[::-1])[0]
    linked = [render.Block("p", [render.Run("One", url="https://x.test")])]
    assert "link" in render.problems(path, linked)[0]


def test_text_cannot_act_as_layout_code(tmp_path):
    text = '#panic("x") *b* \\ $a$ <l> @ref // no'
    pdf, _ = render.make_pdf([render.Block("p", [render.Run(text)])], 10, "T", "A")
    assert "".join(text.split()) in "".join(pymupdf.open("pdf", pdf)[0].get_text().split())


def test_section_order_follows_the_users_resume():
    text = (
        "Asha\nEDUCATION\nLeeds\nWork Experience:\nSkills used: Excel\nI have experience.\nSkills"
    )
    assert render.section_order(text)[:3] == ["education", "experience", "skills"]
    assert render.section_order("") == list(render.DEFAULT_ORDER)


def test_page_shows_and_serves_only_known_files(ready, job_id):  # noqa: F811
    service.save_draft(ready, draft(job_id))
    with TestClient(web.create_app(ready), base_url="http://127.0.0.1:8765") as client:
        url = f"/job/{job_id}"
        assert "See your application" in client.get(url).text
        page = client.get(f"{url}/application").text
        assert "Your files" in page and "Have you taken blood samples?" in page
        assert client.get(f"{url}/preview/1").content.startswith(b"\x89PNG")
        assert client.get(f"{url}/preview/9").status_code == 404
        reply = client.get(f"{url}/file/resume.pdf")
        assert reply.content.startswith(b"%PDF")
        form = {"line": "b-dress", "letter": "Hello", "message": "Hi"}
        assert "Your files are ready" in client.post(f"{url}/application", data=form).text
        assert client.get(f"{url}/file/..%2f..%2fgetajob.db").status_code == 404
        evil = {"origin": "https://evil.test"}
        assert client.post(f"{url}/application", data=form, headers=evil).status_code == 403


def test_a_changed_profile_makes_the_draft_outdated(ready, job_id):  # noqa: F811
    service.save_draft(ready, draft(job_id))
    changed = PROFILE | {"projects": []}
    _write_yaml(ready.profile_path, Profile.model_validate(changed))
    assert service.view(ready, job_id)["outdated"] is True
    with pytest.raises(service.ApplyError):
        service.remake(ready, job_id, set(), "Hello", "Hi")
