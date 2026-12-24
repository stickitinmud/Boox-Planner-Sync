"""TrOCR confidence surfacing + personal lexicon/calibration."""
import json

from boox_planner_sync.calibration import (
    apply_personal, calibrated_confidence, calibration_stats,
    learn_correction, personal_words)
from boox_planner_sync.cli import main
from boox_planner_sync.email_delivery import recognition_report_lines
from boox_planner_sync.ocr import _finalize, parse_engine_output
from boox_planner_sync.pipeline import DayResult
from datetime import date


def test_parse_json_engine_output():
    r = parse_engine_output(json.dumps({
        "text": "0ver hill", "confidence": 0.42,
        "alternatives": [{"text": "over hill", "confidence": 0.40}]}))
    assert r.text == "0ver hill" and r.confidence == 0.42
    assert r.alternatives[0]["text"] == "over hill"
    assert r.low_confidence


def test_parse_plain_text_no_confidence():
    r = parse_engine_output("call bank")
    assert r.text == "call bank" and r.confidence is None
    assert not r.low_confidence


def test_alternative_wins_on_dictionary_prior(tmp_path, monkeypatch):
    monkeypatch.setenv("BPS_OCR_LEXICON_FILE", str(tmp_path / "lex.json"))
    r = _finalize(parse_engine_output({
        "text": "0ver", "confidence": 0.51,
        "alternatives": [{"text": "over", "confidence": 0.49}]}))
    assert r.text == "over"


def test_confident_unknown_not_gated(tmp_path, monkeypatch):
    monkeypatch.setenv("BPS_OCR_LEXICON_FILE", str(tmp_path / "lex.json"))
    r = _finalize(parse_engine_output(
        {"text": "Zqxwv", "confidence": 0.99, "alternatives": []}))
    assert r.text == "Zqxwv"


def test_learn_correction_substitution_and_words(tmp_path):
    f = tmp_path / "lex.json"
    learn_correction("0ver the hill", "over the hill",
                     confidence=0.42, path=f)
    assert apply_personal("0ver again", path=f) == "over again"
    assert "over" in personal_words(path=f)
    stats = calibration_stats(path=f)
    assert stats["samples"] == 1 and stats["exact_rate"] == 0.0


def test_personal_name_joins_rerank_vocabulary(tmp_path, monkeypatch):
    f = tmp_path / "lex.json"
    monkeypatch.setenv("BPS_OCR_LEXICON_FILE", str(f))
    learn_correction("call Wamos", "call Wamos", confidence=0.9, path=f)
    # Near-miss of a personal word now reranks toward it.
    r = _finalize(parse_engine_output(
        {"text": "call Wamoz", "confidence": 0.8, "alternatives": []}))
    assert r.text == "call Wamos"


def test_calibration_shrinks_toward_observed_accuracy(tmp_path):
    f = tmp_path / "lex.json"
    for i in range(10):  # claims 90%, right half the time
        learn_correction("meting" if i % 2 else "meeting", "meeting",
                         confidence=0.90, path=f)
    cal = calibrated_confidence(0.90, path=f)
    assert 0.5 < cal < 0.75
    # Sparse bin: raw confidence passes through.
    assert calibrated_confidence(0.30, path=f) == 0.30
    assert calibrated_confidence(None, path=f) is None


def test_low_confidence_flagged_in_email_report():
    day = DayResult(date=date(2027, 1, 15), pages=[0], kinds=["day"],
                    extract_path=None, ics_path=None, sequence=1,
                    ocr_reports=[{
                        "context": "notes", "text": "0ver hill",
                        "confidence": 0.42, "low_confidence": True,
                        "alternatives": [{"text": "over hill",
                                          "confidence": 0.4}]},
                        {"context": "notes", "text": "call bank",
                         "confidence": 0.97, "low_confidence": False,
                         "alternatives": []}])
    lines = recognition_report_lines(day, "personal")
    assert any("OCR low confidence (42%)" in ln and "over hill" in ln
               for ln in lines)
    assert not any("call bank" in ln for ln in lines)


def test_cli_learn_and_calibration(tmp_path, capsys):
    f = str(tmp_path / "lex.json")
    assert main(["ocr-learn", "--raw", "0ver", "--corrected", "over",
                 "--confidence", "0.42", "--file", f]) == 0
    assert "learned" in capsys.readouterr().out
    assert main(["ocr-calibration", "--file", f]) == 0
    out = capsys.readouterr().out
    assert "personal words: 1" in out and "accuracy=0%" in out
