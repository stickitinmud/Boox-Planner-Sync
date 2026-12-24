"""BPS_OCR=off / BPS_OCR_CMD=off: no OCR calls, generic titles."""

from datetime import date

import pymupdf
import pytest

from boox_planner_sync.ocr import default_ocr, ocr_disabled
from boox_planner_sync.pipeline import process
from boox_planner_sync.state import State
from boox_planner_sync.webdav import Config


@pytest.mark.parametrize(
    "env,cmd",
    [
        ({"BPS_OCR": "off"}, None),
        ({"BPS_OCR": "OFF"}, None),
        ({"BPS_OCR": "none"}, None),
        ({"BPS_OCR": "false"}, None),
        ({"BPS_OCR": "0"}, None),
        ({"BPS_OCR_CMD": "off"}, None),
        ({"BPS_OCR_CMD": "none"}, None),
        ({}, "off"),
        ({}, " None "),
        ({"BPS_OCR": "on", "BPS_OCR_CMD": "off"}, None),  # any off wins
    ],
)
def test_ocr_disabled_values(env, cmd):
    assert ocr_disabled(cmd=cmd, env=env) is True


@pytest.mark.parametrize(
    "env,cmd",
    [
        ({}, None),
        ({"BPS_OCR": "on"}, None),
        ({"BPS_OCR": "true"}, "tesseract stdin stdout --psm 8"),
        ({}, ".venv/bin/python scripts/trocr_ocr.py"),
    ],
)
def test_ocr_enabled_values(env, cmd):
    assert ocr_disabled(cmd=cmd, env=env) is False


def test_default_ocr_off_invokes_nothing(monkeypatch):
    monkeypatch.setenv("BPS_OCR", "off")
    # A command that would fail loudly if it were ever run.
    assert default_ocr(b"png", cmd="boox-no-such-ocr-binary-xyz") is None
    monkeypatch.delenv("BPS_OCR")
    assert default_ocr(b"png", cmd="off") is None
    assert default_ocr(b"png", cmd="none") is None


def _add_bracket_plus_writing(src, dst, page_number):
    """Variant A: bracket 10:00-11:00, plus at 10:00, writing at 10:00."""
    doc = pymupdf.open(src)
    page = doc[page_number]
    page.add_ink_annot([[(14, 70), (14, 110)]])  # bracket vertical
    page.add_ink_annot([[(14, 70), (30, 70)]])  # top cap
    page.add_ink_annot([[(14, 110), (30, 110)]])  # bottom cap
    page.add_ink_annot([[(20, 72), (20, 88)]])  # plus vertical
    page.add_ink_annot([[(12, 80), (28, 80)]])  # plus horizontal
    page.add_ink_annot([[(85, 79), (150, 82)]])  # 10:00 writing
    doc.save(dst)
    doc.close()


def _run(variant_a, tmp_path, monkeypatch, env):
    for key in ("BPS_OCR", "BPS_OCR_CMD"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    base, idx = variant_a
    new = tmp_path / "new.pdf"
    _add_bracket_plus_writing(base, new, idx["day"][date(2027, 1, 2)])
    calls = []

    def forbidden_ocr(png):
        calls.append(png)
        return "Team sync"

    result = process(
        new,
        tmp_path / "out",
        State(tmp_path / "state" / "state.json"),
        baseline_pdf=base,
        ocr_fn=forbidden_ocr,
    )
    return result.days[0], calls


@pytest.mark.parametrize(
    "env", [{"BPS_OCR": "off"}, {"BPS_OCR_CMD": "off"}, {"BPS_OCR_CMD": "none"}]
)
def test_pipeline_ocr_off_no_calls_generic_title(variant_a, tmp_path, monkeypatch, env):
    day, calls = _run(variant_a, tmp_path, monkeypatch, env)
    assert calls == []  # engine never invoked, bracket or plus-gated
    assert day.ocr_lines == []
    # OCR off: no OCR text, glyph tag still transcribes (bracket excluded).
    assert day.ocr_path.read_text() == "Glyphs:\n+ plus [zone=margin, 10:00 AM]\n"
    assert len(day.timed_ics_paths) == 1  # bracket still emits its ICS
    text = day.timed_ics_paths[0].read_text().replace("\r\n ", "")
    assert "SUMMARY:Planner block - 2027-01-02 10:00 AM-11:00 AM" in text
    assert "DTSTART:20270102T100000" in text
    assert day.extract_path is not None and day.extract_path.exists()


def test_pipeline_ocr_on_still_calls(variant_a, tmp_path, monkeypatch):
    day, calls = _run(variant_a, tmp_path, monkeypatch, {"BPS_OCR": "on"})
    assert calls
    assert "SUMMARY:Team sync" in day.timed_ics_paths[0].read_text().replace("\r\n ", "")


def _env(**extra):
    env = {
        "BPS_WEBDAV_URL": "https://cloud.example.com/dav",
        "BPS_WEBDAV_USER": "user",
        "BPS_WEBDAV_PASSWORD": "secret",
        "BPS_PLANNER_PATH": "Planner/planner-2027.pdf",
    }
    env.update(extra)
    return env


def test_config_ocr_off():
    assert Config.from_env(_env()).ocr_enabled is True
    assert Config.from_env(_env(BPS_OCR="off")).ocr_enabled is False
    assert Config.from_env(_env(BPS_OCR_CMD="none")).ocr_enabled is False
    with pytest.raises(SystemExit, match="BPS_OCR"):
        Config.from_env(_env(BPS_OCR="maybe"))
