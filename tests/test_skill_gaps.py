import pytest

from getajob.core import shortlist, skill_gaps
from getajob.core.skill_gaps import SkillGaps
from test_ai import page  # noqa: F401
from test_shortlist import raw, read, ready, review, store  # noqa: F401

WARD = "Care for patients on ward {n}. You need {skill} and 1 year of experience. Team {n}."


def gap(name="Cannulation", terms=("cannulation",), **changes):
    base = {"name": name, "terms": list(terms), "have": "none", "step": "Practise on a model arm."}
    return base | changes


@pytest.fixture
def stored(ready):  # noqa: F811
    """12 nursing adverts: 6 want cannulation, 3 want ALS (two of them too senior), 3 neither."""
    skills = ["cannulation"] * 6 + ["an ALS card"] * 3 + ["patience"] * 3
    titles = ["Staff Nurse"] * 7 + ["Senior Staff Nurse"] * 2 + ["Staff Nurse"] * 3
    store(
        ready,
        *(
            raw(str(n), title=t, description=WARD.format(n=n, skill=s))
            for n, (s, t) in enumerate(zip(skills, titles, strict=True))
        ),
        raw("x", title="Barista", description="Make coffee for nurses. ALS and cannulation."),
    )
    return ready


def save(settings, *gaps):
    return skill_gaps.save(settings, SkillGaps.model_validate({"gaps": list(gaps)}))


def test_adverts_are_counted_once_and_only_for_the_wanted_work(stored):
    # The same text under another spelling of the employer's name is one advert.
    store(stored, raw("again", company="Hospital Zero Group", description=WARD.format(
        n=0, skill="cannulation")))  # fmt: skip
    assert save(stored, gap("ALS", ["ALS"]), gap())["saved"]
    seen = skill_gaps.view(stored)
    assert (seen["adverts"], seen["near"]) == (12, 10)
    assert [(r["gap"].name, r["near"], r["all"]) for r in seen["rows"]] == [
        ("Cannulation", 6, 6),
        ("ALS", 1, 3),
    ]
    assert seen["years"] == {"stated": 12, "low": 12}


@pytest.mark.parametrize(
    ("bad", "problem"),
    [
        (gap("Surgery", ["surgery"]), "no advert contains"),
        (gap("Team 4", ["Team 4"]), "fewer than 2"),
        (gap("Wound care", ["cannulation"]), "already lists"),
        (gap("Lines", ["cannulation", "Wound Care"]), "already lists"),
        (gap(have="some"), "needs the profile_ids"),
        (gap(have="some", profile_ids=["skill-made-up"]), "unknown profile ids"),
    ],
)
def test_invented_or_known_gaps_are_refused(stored, bad, problem):
    result = save(stored, bad)
    assert not result["saved"] and problem in str(result["errors"])
    assert not stored.skill_gaps_path.exists()


def test_a_term_counts_for_one_gap_only(stored):
    assert "another gap" in str(save(stored, gap(), gap("Drips"))["errors"])


def test_a_name_is_not_an_ordinary_word():
    assert skill_gaps._found("Excel", "Good Excel skills")
    assert not skill_gaps._found("Excel", "You will excel here")
    assert not skill_gaps._found("Java", "JavaScript") and not skill_gaps._found("C", "C++")
    assert skill_gaps._found("first aid", "First aid needed")


def test_names_are_offered_without_ordinary_words(stored):
    names = dict(e.rsplit(": ", 1) for e in skill_gaps.context(stored)["names_in_adverts"])
    assert names["ALS"] == "3" and not {"Care", "You", "Team"} & set(names)


def test_a_learned_skill_leaves_the_list(stored):
    save(stored, gap(), gap("ALS", ["ALS"]))

    def learn(profile):
        profile.skills.append(profile.skills[0].model_copy(update={"id": None, "name": "ALS"}))

    shortlist.edit_profile(stored, learn)
    assert [r["gap"].name for r in skill_gaps.view(stored)["rows"]] == ["Cannulation"]


def test_a_broken_file_only_means_making_it_again(stored):
    stored.skill_gaps_path.write_text("gaps: [", encoding="utf-8")
    assert skill_gaps.view(stored)["rows"] == []


def test_too_few_adverts_cost_nothing(ready):  # noqa: F811
    store(ready, raw("1"))
    assert "Only 1 adverts" in skill_gaps.context(ready)["error"]


def test_the_page_from_button_to_list(page, stored):  # noqa: F811
    assert "Find my skill gaps" in page.get("/skills").text
    page.ai.answers = [
        {"gaps": [gap("Surgery", ["surgery"])]},  # sent back
        {"gaps": [gap(step="<script>x</script>")]},
    ]
    page.post("/skills")
    assert page.finish()["failed"] is False
    assert "no advert contains" in str(page.ai.asked[1]["errors"])
    assert "asha@example.com" not in str(page.ai.asked)
    html = page.get("/skills").text
    assert "<b>6 of 10</b>" in html and "6 of all 12" in html and "<script>x" not in html
