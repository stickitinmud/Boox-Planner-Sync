"""BPS_EXTRACT_BASE_URL: the ICS must carry a clickable extract link.

When a base URL is configured, the full URL of the extract PDF
(``<base>/extracts/YYYY/MM/YYYY-MM-DD.pdf``) appears on its own line in
the event DESCRIPTION and as the ATTACH property. Without a base URL,
neither is present.
"""

from datetime import date
from pathlib import Path

from boox_planner_sync.ics import build_ics
from boox_planner_sync.pipeline import extract_url, process
from boox_planner_sync.state import State
from boox_planner_sync.webdav import Config
from conftest import scribble

JAN2 = date(2027, 1, 2)
# Long enough that DESCRIPTION and ATTACH lines must be folded.
BASE = "https://cloud.example.com/remote.php/dav/files/YOURUSER/Planner/Extracts"
URL = f"{BASE}/extracts/2027/01/2027-01-02.pdf"


def unfold(ics: str) -> str:
    """Undo RFC 5545 line folding (CRLF + single space)."""
    return ics.replace("\r\n ", "").replace("\n ", "")


def description_of(ics: str) -> str:
    for line in unfold(ics).splitlines():
        if line.startswith("DESCRIPTION:"):
            return line.removeprefix("DESCRIPTION:")
    raise AssertionError("no DESCRIPTION line")


def test_build_ics_description_and_attach_carry_full_url():
    ics = build_ics(JAN2, 0, "2027-01-02.pdf", ["day"], extract_url=URL)

    # Every physical line fits the 75-octet limit, folding included...
    assert all(len(line.encode()) <= 75 for line in ics.split("\r\n"))
    # ...and unfolding restores the URL exactly, on its own description
    # line (the escaped \n), so calendar clients linkify it whole.
    assert f"\\n{URL}" in description_of(ics)
    assert f"ATTACH:{URL}" in unfold(ics)


def test_build_ics_without_url_has_no_link():
    ics = build_ics(JAN2, 0, "2027-01-02.pdf", ["day"])
    assert "ATTACH:" not in ics
    assert "http" not in description_of(ics)


def test_extract_url_joining():
    rel = Path("extracts/2027/01/2027-01-02.pdf")
    assert extract_url(BASE, rel) == URL
    assert extract_url(BASE + "/", rel) == URL  # no double slash
    assert extract_url(f"  {BASE}  ", rel) == URL
    # Query-style share prefix: relative path appended directly.
    share = "https://cloud.example.com/s/XXXX/download?path="
    assert extract_url(share, rel) == f"{share}extracts/2027/01/2027-01-02.pdf"
    assert extract_url(None, rel) is None
    assert extract_url("", rel) is None
    assert extract_url("   ", rel) is None


def run_pipeline(tmp_path, variant_a, extract_base_url):
    base, idx = variant_a
    new = tmp_path / "new.pdf"
    scribble(base, new, [idx["day"][JAN2]])
    result = process(
        new,
        tmp_path / "out",
        State(tmp_path / "state" / "state.json"),
        baseline_pdf=base,
        extract_base_url=extract_base_url,
    )
    assert [d.date for d in result.days] == [JAN2]
    # Bytes, not read_text(): universal-newline translation would hide
    # the CRLF line endings the folding relies on.
    return result.days[0].ics_path.read_bytes().decode()


def test_pipeline_ics_links_to_extract_pdf(variant_a, tmp_path):
    ics = run_pipeline(tmp_path, variant_a, BASE + "/")
    assert f"\\n{URL}" in description_of(ics)
    assert f"ATTACH:{URL}" in unfold(ics)


def test_pipeline_ics_without_base_url_has_no_link(variant_a, tmp_path):
    ics = run_pipeline(tmp_path, variant_a, None)
    assert "ATTACH:" not in ics
    assert "http" not in description_of(ics)


def test_env_var_wires_through_to_config(monkeypatch):
    for name, value in {
        "BPS_WEBDAV_URL": "https://cloud.example.com/dav",
        "BPS_WEBDAV_USER": "YOURUSER",
        "BPS_WEBDAV_PASSWORD": "app-password-here",
        "BPS_PLANNER_PATH": "Planner/planner-2027.pdf",
        "BPS_EXTRACT_BASE_URL": BASE,
    }.items():
        monkeypatch.setenv(name, value)
    assert Config.from_env().extract_base_url == BASE

    # Set-but-empty (e.g. left blank in .env) means no link, not a
    # relative URL.
    monkeypatch.setenv("BPS_EXTRACT_BASE_URL", "")
    assert Config.from_env().extract_base_url is None
