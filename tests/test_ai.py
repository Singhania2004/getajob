import json
import time
from datetime import date
from threading import Event

import pytest
from docx import Document
from starlette.testclient import TestClient

from getajob.ai import provider, steps
from getajob.ai.provider import AIError, ClaudeCode, Stopped
from getajob.config import load_settings
from getajob.core import shortlist
from getajob.core.db import migrate
from getajob.core.profile.schema import Profile
from getajob.core.profile.store import _write_yaml, load_profile
from getajob.core.search.store import load_searches
from getajob.web import app as web
from test_apply import ADVERT, PROFILE, draft
from test_shortlist import raw, read, ready, review, store  # noqa: F401


class FakeAI:
    """Gives the prepared answers in turn and remembers what it was asked."""

    batch = 30

    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []

    def ask(self, system, prompt, schema, quick, stop):
        self.asked.append(json.loads(prompt) | {"quick": quick, "system": system})
        answer = self.answers.pop(0)
        if callable(answer):
            answer = answer(json.loads(prompt))
        return answer, 1500


def dumped(model):
    return model.model_dump(mode="json", exclude_none=True)


@pytest.fixture
def page(settings, monkeypatch):
    """The page with an AI whose answers a test sets, and a wait for it to finish."""
    migrate(settings)
    ai = FakeAI()
    monkeypatch.setattr(web, "get_provider", lambda s: ai)
    monkeypatch.setattr(ClaudeCode, "status", lambda self: (True, "a test"))
    with TestClient(web.create_app(settings), base_url="http://127.0.0.1:8765") as client:

        def finish():
            for _ in range(200):
                if not (state := client.get("/ai/status").json())["running"]:
                    return state
                time.sleep(0.05)
            raise AssertionError("still running")

        client.ai, client.finish, client.settings = ai, finish, settings
        yield client


RESUME = """Asha Rao
Student Nurse at City Hospital, Jan 2025 to Jun 2025
Changed dressings for 12 patients a day on the ward
Skills: Wound care, Excel
BSc Nursing at Leeds College, 2023 to 2026"""


def resume_file(tmp_path):
    document = Document()
    for text in RESUME.splitlines():
        document.add_paragraph(text)
    document.save(tmp_path / "x.docx")
    return (tmp_path / "x.docx").read_bytes()


def built(skill="Wound care"):
    quote = [{"source": "resume", "quote": "Skills: Wound care, Excel"}]
    return {"basics": {"name": "Asha Rao"}, "skills": [{"name": skill, "evidence": quote}]}


def test_resume_to_profile_on_the_page(page, tmp_path):
    page.ai.answers = [built("Surgery"), built()]  # the invented skill is sent back
    upload = {"resume": ("../../My CV.docx", resume_file(tmp_path))}
    reply = page.post("/profile/build", data={"github": "", "portfolio": ""}, files=upload)
    assert reply.status_code == 200 and page.finish()["failed"] is False
    assert "Surgery" in str(page.ai.asked[1]["errors"])
    assert [p.name for p in page.settings.resume_dir.iterdir()] == ["My CV.docx"]
    assert "Wound care" in page.get("/profile").text


def test_a_file_that_is_no_resume_is_refused(page):
    reply = page.post("/profile/build", files={"resume": ("x.exe", b"MZ")})
    assert "Choose a PDF or Word" in reply.text and page.ai.asked == []


def test_an_invention_repeated_is_never_saved(page, tmp_path):
    page.ai.answers = [built("Surgery")] * 3
    page.post("/profile/build", files={"resume": ("cv.docx", resume_file(tmp_path))})
    state = page.finish()
    assert state["failed"] and "nothing was saved" in state["message"]
    assert load_profile(page.settings)[0] is None


def test_links_are_written_without_losing_the_config(page, tmp_path, monkeypatch):
    path = page.settings.config_path
    path.write_text('# mine\n[general]\ndata_dir = "mydata"  # here\n', encoding="utf-8")
    page.ai.answers = [built()]
    files = {"resume": ("cv.docx", resume_file(tmp_path))}
    monkeypatch.setattr(steps.ingest, "ingest_portfolio", lambda s: None)
    page.post("/profile/build", data={"portfolio": "asha.test"}, files=files)
    page.finish()
    assert "# mine" in path.read_text(encoding="utf-8")
    assert load_settings(path).portfolio_url == "https://asha.test"


def test_edits_on_the_page_are_trusted_and_keep_ids(page):
    _write_yaml(page.settings.profile_path, Profile.model_validate(PROFILE))
    page.get("/profile")
    job = {"kind": "experience", "id": "exp-ward", "title": "Nurse", "company": "City Hospital"}
    job |= {"bullet:b-dress": "Dressed wounds", "bullet:b-chart": "", "new_bullets": "Ran rounds"}
    assert "Saved" in page.post("/profile/edit", data=job).text
    names = {"kind": "skills", "category": ["Clinical", ""], "names": ["Wound care\nTriage", ""]}
    page.post("/profile/edit", data=names)
    page.post("/profile/edit", data={"kind": "projects", "id": "proj-old", "remove": "1"})
    profile, _ = load_profile(page.settings)
    [ward] = profile.experience
    assert (ward.id, ward.title) == ("exp-ward", "Nurse")
    assert [b.text for b in ward.bullets] == ["Dressed wounds", "Ran rounds"]
    assert ward.bullets[0].id == "b-dress" and ward.bullets[1].id
    assert [s.name for s in profile.skills] == ["Wound care", "Triage"]
    assert profile.skills[0].id == "skill-wound"
    assert [p.id for p in profile.projects] == ["proj-app"]
    empty = {"kind": "experience", "id": "exp-ward", "title": "", "company": ""}
    assert "Not saved" in page.post("/profile/edit", data=empty).text


def test_page_edits_do_not_expire_readings(ready):  # noqa: F811
    [job_id] = store(ready, raw("1"))
    shortlist.save_reviews(ready, [review(job_id)])
    shortlist.edit_profile(ready, lambda p: setattr(p.basics, "headline", "Nurse"))
    with shortlist.open_session(ready) as session:
        assert all(e.review for e in shortlist.load_entries(ready, session)[0])


def test_describing_a_search_keeps_the_users_words(page):
    wish = {"name": "Ward work", "request": "changed by the AI", "roles": ["Ward nurse"]}
    page.ai.answers = [wish, wish | {"seniority": {"values": ["entry"]}}]
    page.post("/searches", data={"text": "Ward nursing, no nights"})
    assert "still open" in page.finish()["message"]
    [search] = load_searches(page.settings)
    assert search.request == "Ward nursing, no nights"
    assert "What kind of work" in page.get("/searches").text
    page.post("/searches", data={"id": search.id, "text": "Entry level"})
    page.finish()
    assert "What level should the jobs be aimed at?" in str(page.ai.asked[1]["they_were_asked"])
    [search] = load_searches(page.settings)
    assert search.request == "Ward nursing, no nights\nEntry level"
    page.post(f"/searches/{search.id}", data={"action": "open"})
    page.post(f"/searches/{search.id}", data={"action": "pause"})
    edit = {
        "action": "edit",
        "name": "Wards",
        "roles": "Nurse\nCarer",
        "exclude_keywords": "nights",
    }
    page.post(f"/searches/{search.id}", data=edit)
    [search] = load_searches(page.settings)
    assert search.locations.values == [] and not search.active
    assert (search.name, search.roles) == ("Wards", ["Nurse", "Carer"])
    page.post(f"/searches/{search.id}", data={"action": "delete"})
    assert load_searches(page.settings) == []


def test_review_reads_everything_then_the_best(ready):  # noqa: F811
    ids = store(ready, raw("1"), raw("2", company="Hospital 2"))
    good = [dumped(read(i, 4)) for i in ids]
    invented = good[1] | {"unmet": [{"need": "x", "quote": "never said"}]}
    other = dumped(read(999, 5))  # as if an advert had asked for it
    ai = FakeAI(
        {"jobs": [good[0], invented, other]},
        {"jobs": [good[1]]},
        {"jobs": [dumped(review(i)) for i in ids]},
    )
    text = steps.review_jobs(ready, steps.Run(ai))
    assert text == "Read 2 jobs quickly and reviewed 2 in full."
    assert [len(a["jobs"]) for a in ai.asked] == [2, 1, 2]
    assert [a["quick"] for a in ai.asked] == [True, True, False]


def test_jobs_that_keep_failing_do_not_loop(ready):  # noqa: F811
    store(ready, raw("1"))
    ai = FakeAI({"jobs": []}, {"jobs": [{"nonsense": 1}]})
    assert "1 failed the checks" in steps.review_jobs(ready, steps.Run(ai))


def test_stop_ends_the_work(ready):  # noqa: F811
    store(ready, raw("1"))
    run = steps.Run(FakeAI())
    run.stop.set()
    with pytest.raises(Stopped):
        steps.review_jobs(ready, run)


@pytest.fixture
def job_id(page):
    from getajob.core.search.schema import JobSearch
    from getajob.core.search.store import save_search

    _write_yaml(page.settings.profile_path, Profile.model_validate(PROFILE))
    wish = {"name": "Ward", "request": "Ward nursing", "roles": ["Ward nurse"]}
    save_search(page.settings, JobSearch.model_validate(wish))
    [found] = store(page.settings, raw("1", description=ADVERT, posted_at=date.today()))
    return found


def test_preparing_and_answering_on_the_page(page, job_id):
    first = dumped(draft(job_id))
    fake = first | {"skills": ["skill-made-up"]}
    page.ai.answers = [fake, first | {"job_id": 999}]
    assert "Make my resume" in page.get(f"/job/{job_id}").text
    page.post(f"/job/{job_id}/prepare")
    state = page.finish()
    assert not state["failed"] and state["link"] == f"/job/{job_id}/application"
    assert "skill-made-up" in str(page.ai.asked[1]["errors"])
    assert "asha@example.com" not in str(page.ai.asked)
    shown = page.get(state["link"]).text
    assert "Have you taken blood samples?" in shown

    fact = {"answer": 1, "text": "venepuncture", "category": "Clinical"}
    page.ai.answers = [{"facts": [fact | {"text": "Surgery"}]}, {"facts": [fact]}, first]
    page.post(f"/job/{job_id}/answers", data={"answer:1": "Yes, venepuncture on the ward"})
    assert "Added to your profile: venepuncture" in page.finish()["message"]
    profile, _ = load_profile(page.settings)
    skill = next(s for s in profile.skills if s.name == "venepuncture")
    assert skill.evidence[0].quote.endswith("Yes, venepuncture on the ward")
    assert "Surgery" not in [s.name for s in profile.skills]


def test_a_no_costs_nothing_and_is_not_asked_again(page, job_id):
    first = dumped(draft(job_id))
    page.ai.answers = [first, first]
    page.post(f"/job/{job_id}/prepare")
    page.finish()
    page.post(f"/job/{job_id}/answers", data={"no:1": "1"})
    page.finish()
    assert load_profile(page.settings)[0].lacks == ["venepuncture"]
    assert len(page.ai.asked) == 2  # only the two drafts
    shown = page.get(f"/job/{job_id}/application").text
    assert "Have you taken blood samples?" not in shown and "you said you don" in shown


def test_other_websites_cannot_start_the_ai(page):
    for path in ("/ai/review", "/searches", "/profile/build", "/profile/edit", "/job/1/prepare"):
        headers = {"origin": "https://evil.test"}
        assert page.post(path, data={"text": "x"}, headers=headers).status_code == 403
    assert page.ai.asked == []


# --- running Claude Code ----------------------------------------------------------------


class FakeProcess:
    def __init__(self, out="", waits=0):
        self.out, self.waits, self.killed = out, waits, False

    def communicate(self, given=None, timeout=None):
        if self.waits and not self.killed:
            self.waits -= 1
            raise provider.subprocess.TimeoutExpired("claude", timeout)
        return self.out, ""

    def kill(self):
        self.killed = True


def ask(settings, monkeypatch, process, stop=None):
    seen = []

    def start(self, args, folder):
        seen.extend(args)
        return process

    monkeypatch.setattr(ClaudeCode, "_start", start)
    answer = ClaudeCode(settings).ask("rules", "prompt", {}, True, stop or Event())
    return answer, seen


def test_claude_gets_no_tools_and_its_answer_is_read(settings, monkeypatch):
    usage = {"input_tokens": 5, "cache_read_input_tokens": 900, "output_tokens": 7}
    out = json.dumps({"is_error": False, "structured_output": {"a": 1}, "usage": usage})
    answer, args = ask(settings, monkeypatch, FakeProcess(out, waits=2))
    assert answer == ({"a": 1}, 12)
    assert args[args.index("--tools") + 1] == "" and "--strict-mcp-config" in args
    assert args[args.index("--model") + 1] == "haiku"


@pytest.mark.parametrize(
    ("out", "said"),
    [
        ('{"is_error": true, "result": "You have hit your limit, resets 3pm"}', "resets 3pm"),
        ("not json", "did not answer"),
        ('{"is_error": false, "result": "Sure!"}', "could not finish"),
    ],
)
def test_claude_problems_are_explained(settings, monkeypatch, out, said):
    with pytest.raises(AIError, match=said):
        ask(settings, monkeypatch, FakeProcess(out))


def test_stop_ends_a_running_claude(settings, monkeypatch):
    stop, process = Event(), FakeProcess(waits=99)
    stop.set()
    with pytest.raises(Stopped):
        ask(settings, monkeypatch, process, stop)
    assert process.killed


def test_missing_claude_is_explained(settings, monkeypatch):
    monkeypatch.setattr(provider.shutil, "which", lambda name: None)
    assert ClaudeCode(settings).status()[0] is False
