import copy

import pytest
import yaml

from getajob.core.db import migrate
from getajob.core.profile.schema import Profile
from getajob.core.profile.store import ProfileError, load_profile, save_profile

RESUME = "Asha Rao. Python, C++, C, Go. Built Voxel Net with PyTorch. Fast inference. Wrote tests."


def ev(quote):
    return [{"source": "resume", "quote": quote}]


@pytest.fixture
def ready(settings):
    migrate(settings)
    settings.sources_dir.mkdir(parents=True)
    (settings.sources_dir / "resume.txt").write_text(RESUME, encoding="utf-8")
    return settings


def draft():
    return {
        "basics": {"name": "Asha Rao"},
        "skills": [
            {"name": "C++", "evidence": ev("C++")},
            {"name": "C", "evidence": ev("C, Go")},
        ],
        "projects": [
            {
                "name": "Voxel Net",
                "evidence": ev("Built Voxel Net with PyTorch"),
                "bullets": [
                    {"text": "Fast inference", "evidence": ev("Fast inference")},
                    {"text": "Wrote tests", "evidence": ev("Wrote tests")},
                ],
            }
        ],
    }


def save(settings, data, base=None):
    return save_profile(settings, Profile.model_validate(data), base)


def ids(settings):
    return [i.id for i in load_profile(settings)[0].items()]


def test_first_save_assigns_readable_unique_ids(ready):
    assert load_profile(ready) == (None, None)
    assert save(ready, draft())["version"] == 1
    assert ids(ready) == [
        "skill-c-plus-plus",
        "skill-c",
        "proj-voxel-net",
        "proj-voxel-net-b1",
        "proj-voxel-net-b2",
    ]


def test_resaving_without_ids_keeps_them_and_makes_no_new_version(ready):
    save(ready, draft())
    before = ids(ready)
    result = save(ready, draft(), base=1)
    assert result["version"] == 1 and not any(result["changes"].values())
    assert ids(ready) == before


def test_deleted_ids_are_never_reused(ready):
    save(ready, draft())
    data = draft()
    data["projects"][0]["bullets"].pop()  # drop b2
    assert save(ready, data, 1)["changes"]["removed"] == ["proj-voxel-net-b2"]
    data["projects"][0]["bullets"].append({"text": "Python", "evidence": ev("Python")})
    assert save(ready, data, 2)["changes"]["added"] == ["proj-voxel-net-b3"]


def test_rejected_save_writes_nothing(ready):
    data = draft()
    data["skills"].append({"name": "Kubernetes", "evidence": ev("Kubernetes")})
    result = save(ready, data)
    assert result["saved"] is False and len(result["errors"]) == 1
    assert not ready.profile_path.exists() and load_profile(ready) == (None, None)


def test_stale_base_version_and_unknown_id_are_rejected(ready):
    save(ready, draft())
    assert "current version is 1" in save(ready, draft())["errors"][0]
    data = draft()
    data["skills"][0]["id"] = "skill-made-up"
    assert "unknown id" in save(ready, data, 1)["errors"][0]


def test_manual_edit_is_trusted_versioned_and_survives_later_saves(ready):
    save(ready, draft())
    content = yaml.safe_load(ready.profile_path.read_text(encoding="utf-8"))
    content["skills"].append({"name": "Haskell"})  # no evidence anywhere
    ready.profile_path.write_text(yaml.safe_dump(content), encoding="utf-8")

    profile, version = load_profile(ready)
    assert version == 2 and profile.skills[-1].id == "skill-haskell"
    assert load_profile(ready)[1] == 2  # not recorded twice

    data = profile.model_dump(mode="json", exclude_none=True)
    data["skills"].append({"name": "Go", "evidence": ev("Go")})
    assert save(ready, data, 2)["changes"]["added"] == ["skill-go"]

    # Trust covers the item as the user wrote it, not a changed version of it.
    altered = copy.deepcopy(data)
    altered["skills"][2]["name"] = "Haskell and Erlang"
    assert save(ready, altered, 3)["saved"] is False


@pytest.mark.parametrize("bad", ["skills: [", "basics: {name: A}\nskils: []\n"])
def test_broken_yaml_is_reported_and_not_overwritten(ready, bad):
    save(ready, draft())
    ready.profile_path.write_text(bad, encoding="utf-8")
    with pytest.raises(ProfileError):
        load_profile(ready)
    with pytest.raises(ProfileError):
        save(ready, draft(), 1)
    assert ready.profile_path.read_text(encoding="utf-8") == bad
