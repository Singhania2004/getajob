import docx
import httpx
import pymupdf
import pytest
import respx

from getajob.core.profile import ingest
from getajob.core.profile.ingest import IngestError, load_sources

BODY = "Asha Rao, backend engineer. " * 8


def make_pdf(path, text=BODY):
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_textbox(pymupdf.Rect(50, 50, 550, 400), text)
    page.insert_link(
        {"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(0, 0, 9, 9), "uri": "https://a.test/me"}
    )
    doc.save(path)
    doc.close()


def test_pdf_from_resume_dir_includes_links_and_is_stored(settings):
    settings.resume_dir.mkdir()
    make_pdf(settings.resume_dir / "cv.pdf")
    result = ingest.ingest_resume(settings)
    assert "Asha Rao" in result["text"] and "https://a.test/me" in result["text"]
    assert load_sources(settings) == {"resume": result["text"]}


def test_docx_reads_paragraphs_and_tables(settings, tmp_path):
    document = docx.Document()
    document.add_paragraph(BODY)
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text, table.cell(0, 1).text = "Python", "Expert"
    document.save(str(tmp_path / "cv.docx"))
    text = ingest.ingest_resume(settings, str(tmp_path / "cv.docx"))["text"]
    assert "backend engineer" in text and "Python | Expert" in text


def test_resume_errors(settings, tmp_path):
    with pytest.raises(IngestError, match="No PDF or DOCX"):
        ingest.ingest_resume(settings)
    with pytest.raises(IngestError, match="Unsupported"):
        ingest.ingest_resume(settings, "secrets.txt")
    with pytest.raises(IngestError, match="not found"):
        ingest.ingest_resume(settings, "nope.pdf")
    (tmp_path / "bad.pdf").write_bytes(b"not a pdf")
    with pytest.raises(IngestError, match="Could not read"):
        ingest.ingest_resume(settings, str(tmp_path / "bad.pdf"))
    make_pdf(tmp_path / "scan.pdf", "x")
    with pytest.raises(IngestError, match="almost no text"):
        ingest.ingest_resume(settings, str(tmp_path / "scan.pdf"))


def repo(name, fork=False):
    return {
        "name": name,
        "full_name": f"asha/{name}",
        "html_url": f"https://github.com/asha/{name}",
        "fork": fork,
        "language": "Python",
        "pushed_at": "2026-01-02T00:00:00Z",
    }


@respx.mock
def test_github_skips_forks_and_cleans_readmes(settings, monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    api = "https://api.github.com"
    respx.get(f"{api}/users/asha/repos").respond(
        json=[repo("voxel"), repo("empty"), repo("copied", fork=True)]
    )
    readme = '<div align="center">\n# Voxel\n![x](y.png)\n[![Flask](b.svg)](#)\nBuilt it\n</div>'
    respx.get(f"{api}/repos/asha/voxel/readme").respond(text=readme)
    respx.get(f"{api}/repos/asha/empty/readme").respond(404)
    text = ingest.ingest_github(settings, "https://github.com/asha")["text"]
    assert "Built it" in text and "Flask" in text and "Last push: 2026-01-02" in text
    assert "y.png" not in text and "<div" not in text and "copied" not in text


@respx.mock
def test_github_errors_keep_previous_text(settings):
    settings.sources_dir.mkdir(parents=True)
    (settings.sources_dir / "github.txt").write_text("old", encoding="utf-8")
    route = respx.get("https://api.github.com/users/asha/repos")
    route.respond(403)
    with pytest.raises(IngestError, match="rate limit"):
        ingest.ingest_github(settings, "asha")
    route.mock(side_effect=httpx.ConnectError("down"))
    with pytest.raises(IngestError, match="failed"):
        ingest.ingest_github(settings, "asha")
    with pytest.raises(IngestError, match="Not a GitHub username"):
        ingest.ingest_github(settings, "asha/../../x")
    assert load_sources(settings) == {"github": "old"}


@respx.mock
def test_portfolio_includes_data_only_present_in_scripts(settings):
    script = """const cfg = {a:1}; const projects = [ {title:"Drone ]", tech:["ROS 2"]} ]; run();"""
    tags = "<p><span>PyTorch</span><span>CNNs</span></p>"
    page = (
        f"<html><body><article><p>{BODY}</p>{tags}</article><script>{script}</script></body></html>"
    )
    respx.get("https://a.test/").respond(html=page)
    text = ingest.ingest_portfolio(settings, "https://a.test/")["text"]
    assert "backend engineer" in text
    assert "PyTorchCNNs" not in text and "CNNs" in text
    assert '[ {title:"Drone ]", tech:["ROS 2"]} ]' in text and "run()" not in text


def test_portfolio_rejects_non_http(settings):
    with pytest.raises(IngestError, match="http"):
        ingest.ingest_portfolio(settings, "file:///etc/passwd")
