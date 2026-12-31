"""The installer's promises, with a stand-in for uv: nothing is downloaded or installed."""

import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "install.ps1"
pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")


@pytest.fixture
def install(tmp_path):
    release = tmp_path / "release.zip"
    files = {
        "pyproject.toml": 'name = "getajob"\n', "src/getajob/new.py": "", "README.md": "new",
        "config.example.toml": "example", "companies.toml": "starter list",
    }  # fmt: skip
    with zipfile.ZipFile(release, "w") as archive:
        for name, text in files.items():
            archive.writestr(f"getajob-main/{name}", text)
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "uv.cmd").write_text("@exit /b 0\n")
    shell = shutil.which("powershell")

    def run(folder, source=release):
        folder.mkdir(exist_ok=True)
        env = os.environ | {"GETAJOB_ZIP": str(source), "PATH": f"{tools};{os.environ['PATH']}"}
        command = f"Get-Content -Raw -LiteralPath '{SCRIPT}' | Invoke-Expression"
        args = [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command]
        done = subprocess.run(args, cwd=folder, env=env, capture_output=True, text=True, timeout=60)
        return done.stdout

    return run


def test_a_new_folder_then_an_update_that_keeps_what_is_yours(install, tmp_path):
    here = tmp_path / "my jobs"
    assert "getajob is installed" in install(here)
    home = here / "getajob"
    assert (home / "config.toml").read_text() == "example"
    assert (home / "companies.toml").read_text() == "starter list"

    mine = ["config.toml", "companies.toml", "data/getajob.db", "resume/cv.pdf", "notes.txt"]
    for name in mine:
        (home / name).parent.mkdir(exist_ok=True)
        (home / name).write_text("mine")
    (home / "src/getajob/old.py").write_text("")
    (home / "README.md").write_text("old")
    assert "up to date" in install(home)  # pasted inside the folder this time
    assert all((home / name).read_text() == "mine" for name in mine)
    assert (home / "README.md").read_text() == "new"
    assert [f.name for f in (home / "src/getajob").iterdir()] == ["new.py"]
    assert not (home / "getajob").exists() and not (home / "src.old").exists()


def test_it_stops_before_changing_anything(install, tmp_path):
    other = tmp_path / "other" / "getajob"
    other.mkdir(parents=True)
    (other / "thesis.txt").write_text("mine")
    assert "holds something else" in install(other.parent)
    assert [f.name for f in other.iterdir()] == ["thesis.txt"]

    clone = tmp_path / "clone" / "getajob"
    (clone / ".git").mkdir(parents=True)
    assert "git pull" in install(clone.parent)

    wrong = tmp_path / "wrong.zip"
    with zipfile.ZipFile(wrong, "w") as archive:
        archive.writestr("something/else.txt", "")
    assert "nothing was changed" in install(tmp_path / "empty", wrong)
    assert list((tmp_path / "empty").iterdir()) == []


def test_old_powershell_can_read_it():
    assert SCRIPT.read_bytes().isascii()
