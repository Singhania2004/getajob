import pytest
from pydantic import ValidationError

from getajob.core.search.questions import review
from getajob.core.search.schema import JobSearch
from getajob.core.search.store import SearchError, delete_search, load_searches, save_search

BASE = {"name": "Nursing jobs", "request": "ward nurse, nights are fine", "roles": ["Staff Nurse"]}
ESSENTIALS = {
    "employment_types": {"values": ["full_time"]},
    "locations": {"values": ["Leeds"], "strength": "must"},
    "work_modes": {"values": ["onsite"]},
    "seniority": {"values": ["mid"]},
}


def search(**fields):
    return JobSearch.model_validate({**BASE, **fields})


def asked(s):
    return [f for q in review(s)["ask_now"] for f in q["fields"]]


def test_only_missing_essentials_are_asked():
    assert asked(search()) == ["employment_types", "locations", "work_modes", "seniority"]
    assert asked(search(work_modes={"values": ["remote"]})) == [
        "employment_types",
        "locations",
        "seniority",
    ]
    assert review(search(**ESSENTIALS))["ready"] is True


def test_no_preference_is_an_answer():
    open_ended = {field: {"values": []} for field in ESSENTIALS}
    assert review(search(**open_ended))["ready"] is True


def test_assumptions_are_flagged_and_can_never_filter_jobs_out():
    s = search(**ESSENTIALS | {"seniority": {"values": ["entry"], "basis": "assumed"}})
    assert review(s)["confirm"] == {"seniority": {"values": ["entry"]}}
    with pytest.raises(ValidationError, match="assumed preference cannot be 'must'"):
        search(seniority={"values": ["entry"], "basis": "assumed", "strength": "must"})


def test_optional_topics_shrink_as_they_are_answered():
    assert "minimum pay" in review(search())["optional"]
    paid = search(salary={"minimum": 30000, "currency": "GBP", "period": "year"})
    assert "minimum pay" not in review(paid)["optional"]


@pytest.mark.parametrize(
    "fields",
    [
        {"roles": []},
        {"salary": {"minimum": 100}},
        {"seniority": {"values": ["wizard"]}},
        {"companies": {"values": ["Acme"]}, "exclude_companies": ["ACME"]},
        {"locations": {"values": [], "strength": "must"}},
    ],
)
def test_invalid_searches_are_rejected(fields):
    with pytest.raises(ValidationError):
        search(**fields)


def test_create_update_delete(settings):
    result = save_search(settings, search())
    assert result["search"]["id"] == "nursing-jobs" and result["review"]["ready"] is False
    with pytest.raises(SearchError, match="exists"):
        save_search(settings, search())
    with pytest.raises(SearchError, match="No search"):
        save_search(settings, search(id="nope"))

    save_search(settings, search(name="Teaching", roles=["Teacher"]))
    save_search(settings, search(id="nursing-jobs", **ESSENTIALS))
    first, second = load_searches(settings)
    assert first.locations.strength == "must" and second.id == "teaching"

    delete_search(settings, "teaching")
    assert [s.id for s in load_searches(settings)] == ["nursing-jobs"]


def test_hand_edited_file(settings):
    settings.searches_path.parent.mkdir(parents=True)
    settings.searches_path.write_text(
        "- name: Chef\n  request: chef\n  roles: [Chef]\n", encoding="utf-8"
    )
    assert load_searches(settings)[0].id == "chef"
    for bad in ("- name: Chef\n", "name: Chef\n", "- ["):
        settings.searches_path.write_text(bad, encoding="utf-8")
        with pytest.raises(SearchError):
            save_search(settings, search())
        assert settings.searches_path.read_text(encoding="utf-8") == bad
