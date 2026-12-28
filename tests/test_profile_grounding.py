"""Fabricated claims must be rejected; honest rephrasing must pass."""

import pytest

from getajob.core.profile.grounding import (
    check_profile,
    contains_term,
    normalize,
    unsupported_tokens,
)
from getajob.core.profile.schema import Profile

RESUME = """Asha Rao
asha@example.com
Skills: Python | C++ | JavaScript | ROS 2
Backend Intern at Acme Labs, Jan 2025 – Mar 2025
Built a REST API with Fast\u200bAPI serving 1,200 users, cutting latency by 30%.
Voxel Net: reconstructs 32³ grids using PyTorch
"""
SOURCES = {"resume": RESUME}
JOB_QUOTE = "Backend Intern at Acme Labs, Jan 2025 - Mar 2025"
API_QUOTE = "Built a REST API with FastAPI serving 1,200 users, cutting latency by 30%."


def ev(quote, source="resume"):
    return [{"source": source, "quote": quote}]


def build(**sections):
    return Profile.model_validate({"basics": {"name": "Asha Rao"}, **sections})


def job(bullet="Built a REST API", quote=API_QUOTE, **fields):
    base = {"title": "Backend Intern", "company": "Acme Labs", "evidence": ev(JOB_QUOTE)}
    return build(
        experience=[{**base, **fields, "bullets": [{"text": bullet, "evidence": ev(quote)}]}]
    )


def test_honest_profile_passes():
    profile = job("Reduced latency 30% for 1200 users with a FastAPI service.", start="Jan 2025")
    assert check_profile(profile, SOURCES) == []


@pytest.mark.parametrize(
    "text",
    [
        "Cut latency by 45%.",
        "Served 12,000 users.",
        "Built a REST API with FastAPI on Kubernetes.",
        "Built a REST API at Google.",
        "Built a GraphQL-based API.",
    ],
)
def test_fabricated_bullet_is_rejected(text):
    errors = check_profile(job(text), SOURCES)
    assert len(errors) == 1 and "absent from its evidence" in errors[0]


@pytest.mark.parametrize(
    "fields",
    [
        {"company": "Globex"},
        {"title": "Senior Backend Engineer"},
        {"start": "Jan 2023"},
        {"location": "Berlin"},
    ],
)
def test_fabricated_job_fact_is_rejected(fields):
    assert "does not appear" in check_profile(job(**fields), SOURCES)[0]


def test_invented_quote_is_rejected():
    errors = check_profile(job(quote="Led a team of engineers"), SOURCES)
    assert "quote not found in resume" in errors[0]


def test_real_quote_cannot_support_an_unrelated_skill():
    profile = build(skills=[{"name": "Kubernetes", "evidence": ev("Python | C++")}])
    assert "'Kubernetes' does not appear" in check_profile(profile, SOURCES)[0]


def test_missing_evidence_and_missing_source():
    profile = build(
        skills=[{"name": "Python"}, {"name": "C++", "evidence": ev("C++", source="github")}]
    )
    errors = check_profile(profile, SOURCES)
    assert "no evidence" in errors[0] and "'github' has not been ingested" in errors[1]


def test_fabricated_project_tech_and_link():
    project = {
        "name": "Voxel Net",
        "tech": ["PyTorch", "TensorFlow"],
        "links": ["https://github.com/someone/else"],
        "evidence": ev("Voxel Net: reconstructs 32³ grids using PyTorch"),
    }
    errors = check_profile(build(projects=[project]), SOURCES)
    assert len(errors) == 2 and "TensorFlow" in errors[0] and "link not found" in errors[1]


def test_fabricated_basics():
    basics = {"name": "Asha Rao", "email": "x@evil.test", "headline": "Engineer at Google"}
    errors = check_profile(Profile.model_validate({"basics": basics}), SOURCES)
    assert len(errors) == 2


def test_user_statements_support_only_what_was_said():
    said = ev("I also know Rust", source="user")
    assert check_profile(build(skills=[{"name": "Rust", "evidence": said}]), SOURCES) == []
    assert check_profile(build(skills=[{"name": "Go", "evidence": said}]), SOURCES)


def test_term_matching_respects_boundaries():
    text = normalize("C++ | JavaScript | Node.js | 32³")
    assert not contains_term("C", text)
    assert not contains_term("Java", text)
    assert contains_term("C++", text) and contains_term("node.js", text)
    assert "32^3" in text


def test_words_starting_with_a_digit():
    support = normalize("a 3D CNN decoder")
    assert unsupported_tokens("Built a 3D CNN", support) == []
    assert unsupported_tokens("Built a 4K pipeline", support) == ["4", "4K"]


def test_a_month_may_be_written_out():
    assert unsupported_tokens("Joined in September", "city hospital, sep 2024") == []
    assert unsupported_tokens("Joined in March", "city hospital, sep 2024") == ["March"]
