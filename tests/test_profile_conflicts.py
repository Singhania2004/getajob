import pytest
import yaml

from getajob.core.db import migrate
from getajob.core.profile.schema import Profile
from getajob.core.profile.store import load_profile, save_profile

SOURCES = {
    "resume": "Asha Rao. Backend Intern at Acme, 2025.",
    "portfolio": "Platform Intern at Acme. Drone Nav, year 2023, https://git.test/nav",
    "github": "Repository nav: a chess engine. Created 2024. https://git.test/nav",
}


def opt(source, quote, value=None):
    return {"source": source, "quote": quote, "value": value}


TITLE = {
    "field": "title",
    "options": [
        opt("portfolio", "Platform Intern at Acme", "Platform Intern"),
        opt("resume", "Backend Intern at Acme", "Backend Intern"),
    ],
}
DATE = {
    "field": "date",
    "options": [opt("portfolio", "year 2023", "2023"), opt("github", "Created 2024", "2024")],
}
LINK = {
    "field": "links",
    "options": [
        opt("portfolio", "https://git.test/nav", "https://git.test/nav"),
        opt("github", "a chess engine"),
    ],
}


@pytest.fixture
def ready(settings):
    migrate(settings)
    settings.sources_dir.mkdir(parents=True)
    for name, text in SOURCES.items():
        (settings.sources_dir / f"{name}.txt").write_text(text, encoding="utf-8")
    return settings


def profile(title=TITLE, project=(DATE, LINK)):
    job = {"title": "Platform Intern", "company": "Acme", "conflicts": [title] if title else []}
    nav = {"name": "Drone Nav", "date": "2023", "links": ["https://git.test/nav"]}
    return Profile.model_validate(
        {
            "basics": {"name": "Asha Rao"},
            "experience": [
                {**job, "evidence": [{"source": "portfolio", "quote": "Platform Intern at Acme"}]}
            ],
            "projects": [
                {
                    **nav,
                    "conflicts": list(project),
                    "evidence": [{"source": "portfolio", "quote": "Drone Nav, year 2023"}],
                }
            ],
        }
    )


def test_resume_wins_and_unsettled_details_are_left_out(ready):
    result = save_profile(ready, profile())
    assert result["saved"], result
    saved, _ = load_profile(ready)
    assert saved.experience[0].title == "Backend Intern"
    assert saved.projects[0].date is None and saved.projects[0].links == []
    assert [d["decision"].split(":")[0] for d in result["decisions"]] == [
        "used resume",
        "left out",
        "left out",
    ]


def test_primary_source_is_configurable(ready):
    ready.primary_source = "portfolio"
    save_profile(ready, profile())
    saved, _ = load_profile(ready)
    assert saved.experience[0].title == "Platform Intern"
    assert saved.projects[0].date == "2023"
    assert saved.projects[0].links == ["https://git.test/nav"]


def test_user_statement_beats_the_resume(ready):
    title = {
        **TITLE,
        "options": [*TITLE["options"], opt("user", "I was an SRE Intern", "SRE Intern")],
    }
    save_profile(ready, profile(title=title))
    assert load_profile(ready)[0].experience[0].title == "SRE Intern"


def test_required_field_falls_back_instead_of_vanishing(ready):
    name = {
        "field": "name",
        "options": [
            opt("github", "Repository nav", "nav"),
            opt("portfolio", "Drone Nav", "Drone Nav"),
        ],
    }
    save_profile(ready, profile(project=[name]))
    assert load_profile(ready)[0].projects[0].name == "Drone Nav"


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ([opt("portfolio", "year 2023", "2021"), opt("github", "Created 2024")], "does not appear"),
        ([opt("portfolio", "year 2023", "2023"), opt("github", "Created 1999")], "quote not found"),
        ([opt("github", "Created 2024", "2024")] * 2, "two different sources"),
        ([opt("portfolio", "year 2023"), opt("github", "Created 2024")], "needs a value"),
    ],
)
def test_fabricated_or_malformed_conflicts_are_rejected(ready, options, message):
    result = save_profile(ready, profile(project=[{"field": "date", "options": options}]))
    assert result["saved"] is False and message in result["errors"][0]


def test_manual_correction_is_not_overwritten_by_the_old_decision(ready):
    save_profile(ready, profile())
    content = yaml.safe_load(ready.profile_path.read_text(encoding="utf-8"))
    content["projects"][0]["date"] = "2022"
    ready.profile_path.write_text(yaml.safe_dump(content), encoding="utf-8")
    current, version = load_profile(ready)
    assert version == 2
    assert save_profile(ready, current, version)["version"] == 2
    assert load_profile(ready)[0].projects[0].date == "2022"
