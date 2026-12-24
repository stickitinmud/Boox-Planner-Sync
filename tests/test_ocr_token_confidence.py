"""Token-level TrOCR confidence: parse, weakest, report, script."""
import importlib.util
import json
import math
from datetime import date
from pathlib import Path

from boox_planner_sync.email_delivery import recognition_report_lines
from boox_planner_sync.ocr import _finalize, is_low_confidence, parse_engine_output
from boox_planner_sync.pipeline import DayResult

TOKENS = [
    {"text": " 0", "probability": 0.31, "position": 0, "char_offset": 0},
    {"text": "ver", "probability": 0.97, "position": 1, "char_offset": 2},
    {"text": " hill", "probability": 0.99, "position": 2, "char_offset": 5},
]


def _trocr_module():
    path = Path(__file__).parent.parent / "scripts" / "trocr_ocr.py"
    spec = importlib.util.spec_from_file_location("trocr_ocr", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_parse_tokens_and_derive_weakest():
    r = parse_engine_output(json.dumps({
        "text": "0ver hill", "confidence": 0.88,
        "alternatives": [], "tokens": TOKENS}))
    assert [t["text"] for t in r.tokens] == [" 0", "ver", " hill"]
    assert r.weakest_token["text"] == " 0"
    assert r.weakest_token["probability"] == 0.31
    assert r.weakest_token["position"] == 0
    # Sequence averages out fine; the weak token still flags it.
    assert r.low_confidence
    assert r.report("notes")["weakest_token"]["position"] == 0


def test_confident_tokens_do_not_flag():
    r = parse_engine_output({
        "text": "over hill", "confidence": 0.95, "alternatives": [],
        "tokens": [{"text": " over", "probability": 0.93, "position": 0},
                   {"text": " hill", "probability": 0.98, "position": 1}]})
    assert not r.low_confidence
    assert not is_low_confidence(None, None)  # plain engine: unknown
    assert is_low_confidence(None, {"probability": 0.2})


def test_token_threshold_env(monkeypatch):
    monkeypatch.setenv("BPS_OCR_LOW_TOKEN_CONFIDENCE", "0.20")
    assert not is_low_confidence(0.95, {"probability": 0.31})


def test_garbage_tokens_sanitised():
    r = parse_engine_output({
        "text": "hi", "confidence": 0.9,
        "tokens": [{"text": " hi", "probability": 7},
                   {"nope": 1}, "junk",
                   {"text": "!", "probability": "x"}]})
    assert r.tokens[0]["probability"] == 1.0  # clamped
    assert r.tokens[1]["probability"] is None
    assert r.weakest_token["text"] == " hi"


def test_finalize_keeps_tokens_when_top_beam_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("BPS_OCR_LEXICON_FILE", str(tmp_path / "lex.json"))
    r = _finalize(parse_engine_output({
        "text": "0ver hill", "confidence": 0.88,
        "alternatives": [], "tokens": TOKENS}))
    assert r.text == "over hill"  # dictionary rerank still applies
    # Tokens describe the raw reading, weakest ' 0' included.
    assert r.weakest_token["text"] == " 0"
    assert r.low_confidence


def test_finalize_drops_tokens_when_alternative_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("BPS_OCR_LEXICON_FILE", str(tmp_path / "lex.json"))
    r = _finalize(parse_engine_output({
        "text": "zqxwv", "confidence": 0.51,
        "alternatives": [{"text": "over", "confidence": 0.49}],
        "tokens": TOKENS[:2]}))
    assert r.text == "over"
    # Tokens belonged to the discarded top beam: not attributed.
    assert r.tokens == [] and r.weakest_token is None


def test_email_report_shows_weakest_token():
    day = DayResult(date=date(2027, 1, 15), pages=[0], kinds=["day"],
                    extract_path=None, ics_path=None, sequence=1,
                    ocr_reports=[{
                        "context": "notes", "text": "over hill",
                        "confidence": 0.88, "low_confidence": True,
                        "alternatives": [], "tokens": TOKENS,
                        "weakest_token": TOKENS[0]},
                        {"context": "notes", "text": "call bank",
                         "confidence": 0.97, "low_confidence": False,
                         "alternatives": [], "tokens": [],
                         "weakest_token": None}])
    lines = recognition_report_lines(day, "personal")
    assert any("weakest token (raw reading) ' 0' 31% at position 0" in ln
               for ln in lines)
    assert not any("call bank" in ln for ln in lines)


def test_script_build_tokens_filters_specials_and_stops_at_eos():
    mod = _trocr_module()
    tokens, weakest = mod.build_tokens(
        [10, 11, 12, 2, 13],
        [math.log(0.31), math.log(0.97), math.log(0.99),
         math.log(0.5), math.log(0.1)],
        ["\u25810", "ver", "\u2581hill", "</s>", "junk"],
        special_ids={2, 0})
    assert [t["text"] for t in tokens] == [" 0", "ver", " hill"]
    assert [t["position"] for t in tokens] == [0, 1, 2]
    assert [t["char_offset"] for t in tokens] == [0, 2, 5]
    assert abs(weakest["probability"] - 0.31) < 1e-9
    assert weakest["position"] == 0
    assert mod.build_tokens([], [], []) == ([], None)


def test_ocr_page_entry_carries_tokens(variant_a, tmp_path, monkeypatch):
    import pymupdf
    from boox_planner_sync.ocr import ocr_page
    from test_glyphs_ocr import JAN2, _add_plus_and_writing
    monkeypatch.setenv("BPS_OCR_LEXICON_FILE", str(tmp_path / "lex.json"))
    base, idx = variant_a
    new = tmp_path / "new.pdf"
    _add_plus_and_writing(base, new, idx["day"][JAN2])
    payload = {"text": "0ver hill", "confidence": 0.88,
               "alternatives": [], "tokens": TOKENS}
    with pymupdf.open(new) as doc:
        entries = ocr_page(doc[idx["day"][JAN2]],
                           ocr_fn=lambda png: payload)
    assert len(entries) == 1
    assert entries[0].weakest_token["text"] == " 0"
    assert entries[0].tokens[1]["probability"] == 0.97


def test_cli_ocr_test_prints_tokens(variant_a, tmp_path, monkeypatch, capsys):
    from boox_planner_sync.cli import main
    from test_glyphs_ocr import JAN2, _add_plus_and_writing
    monkeypatch.setenv("BPS_OCR_LEXICON_FILE", str(tmp_path / "lex.json"))
    base, idx = variant_a
    new = tmp_path / "new.pdf"
    _add_plus_and_writing(base, new, idx["day"][JAN2])
    fake = tmp_path / "fake_ocr.py"
    fake.write_text(
        "import json,sys; sys.stdin.buffer.read(); print(json.dumps("
        + repr({"text": "0ver hill", "confidence": 0.88,
                "alternatives": [], "tokens": TOKENS}) + "))\n")
    monkeypatch.setenv("BPS_OCR_CMD", f"{__import__('sys').executable} {fake}")
    monkeypatch.delenv("BPS_OCR", raising=False)
    assert main(["ocr-test", str(new), "--page",
                 str(idx["day"][JAN2] + 1)]) == 0
    out = capsys.readouterr().out
    assert "tokens:" in out and "' 0'=31%" in out
    assert "weakest token (raw reading): ' 0' 31% at position 0" in out
