"""Model-once-per-poll: persistent serve engine, plain fallback."""
import json
import sys
import time

import pytest

from boox_planner_sync import ocr
from boox_planner_sync.ocr import close_ocr_engine, default_ocr_result

SERVE_ENGINE = '''
import base64, json, sys
starts = sys.argv[1]
with open(starts, "a") as fh:
    fh.write("start\\n")
if "--serve" in sys.argv:
    for line in sys.stdin:
        req = json.loads(line)
        png = base64.b64decode(req["png_b64"]).decode()
        print(json.dumps({
            "text": "read " + png, "confidence": 0.9,
            "alternatives": [{"text": "alt " + png, "confidence": 0.4}],
            "tokens": [{"text": " read", "probability": 0.31,
                        "position": 0, "char_offset": 0}],
            "weakest_token": {"text": " read", "probability": 0.31,
                              "position": 0, "char_offset": 0}}),
              flush=True)
else:
    sys.stdin.buffer.read()
    print(json.dumps({"text": "one-shot", "confidence": 0.8,
                      "alternatives": [], "tokens": [],
                      "weakest_token": None}))
'''

PLAIN_ENGINE = '''
import sys
with open(sys.argv[1], "a") as fh:
    fh.write("start\\n")
sys.stdin.buffer.read()
print("plain text reading")
'''


@pytest.fixture(autouse=True)
def _clean_engine(monkeypatch):
    monkeypatch.delenv("BPS_OCR_PERSISTENT", raising=False)
    monkeypatch.delenv("BPS_OCR", raising=False)
    close_ocr_engine(reset=True)
    yield
    close_ocr_engine(reset=True)


def _write(tmp_path, name, body):
    path = tmp_path / name
    path.write_text(body)
    return path


def test_trocr_named_engine_spawns_once_for_many_crops(tmp_path):
    starts = tmp_path / "starts.txt"
    engine = _write(tmp_path, "trocr_ocr.py", SERVE_ENGINE)
    cmd = f"{sys.executable} {engine} {starts}"
    results = [default_ocr_result(f"crop{i}".encode(), cmd=cmd)
               for i in range(5)]
    assert [r.text for r in results] == [f"read crop{i}" for i in range(5)]
    assert all(r.confidence == 0.9 for r in results)
    assert all(r.alternatives[0]["confidence"] == 0.4 for r in results)
    assert all(r.weakest_token["probability"] == 0.31 for r in results)
    assert starts.read_text().splitlines() == ["start"]  # model once


def test_plain_text_engine_stays_one_shot_per_crop(tmp_path):
    starts = tmp_path / "starts.txt"
    engine = _write(tmp_path, "fake_tesseract.py", PLAIN_ENGINE)
    cmd = f"{sys.executable} {engine} {starts}"
    for _ in range(3):
        result = default_ocr_result(b"png", cmd=cmd)
        assert result.text == "plain text reading"
        assert result.confidence is None and result.tokens == []
    assert len(starts.read_text().splitlines()) == 3


def test_persistent_off_forces_one_shot(tmp_path, monkeypatch):
    monkeypatch.setenv("BPS_OCR_PERSISTENT", "off")
    starts = tmp_path / "starts.txt"
    engine = _write(tmp_path, "trocr_ocr.py", SERVE_ENGINE)
    cmd = f"{sys.executable} {engine} {starts}"
    assert default_ocr_result(b"a", cmd=cmd).text == "one-shot"
    assert default_ocr_result(b"b", cmd=cmd).text == "one-shot"
    assert len(starts.read_text().splitlines()) == 2


def test_persistent_on_appends_serve_to_any_command(tmp_path, monkeypatch):
    monkeypatch.setenv("BPS_OCR_PERSISTENT", "on")
    starts = tmp_path / "starts.txt"
    engine = _write(tmp_path, "my_engine.py", SERVE_ENGINE)
    cmd = f"{sys.executable} {engine} {starts}"
    assert default_ocr_result(b"x", cmd=cmd).text == "read x"
    assert default_ocr_result(b"y", cmd=cmd).text == "read y"
    assert starts.read_text().splitlines() == ["start"]


def test_serve_failure_falls_back_one_shot_and_stops_respawning(tmp_path):
    starts = tmp_path / "starts.txt"
    body = '''
import sys
with open(sys.argv[1], "a") as fh:
    fh.write("serve\\n" if "--serve" in sys.argv else "oneshot\\n")
if "--serve" in sys.argv:
    sys.exit(3)
sys.stdin.buffer.read()
print("recovered plain")
'''
    engine = _write(tmp_path, "trocr_ocr.py", body)
    cmd = f"{sys.executable} {engine} {starts}"
    assert default_ocr_result(b"a", cmd=cmd).text == "recovered plain"
    assert default_ocr_result(b"b", cmd=cmd).text == "recovered plain"
    # one failed serve spawn, then one-shot only -- no respawn loop
    assert starts.read_text().splitlines() == [
        "serve", "oneshot", "oneshot"]


def test_serve_timeout_degrades_to_one_shot(tmp_path, monkeypatch):
    monkeypatch.setenv("BPS_OCR_TIMEOUT", "1")
    body = '''
import sys, time
if "--serve" in sys.argv:
    for line in sys.stdin:
        time.sleep(30)
else:
    sys.stdin.buffer.read()
    print("after timeout")
'''
    engine = _write(tmp_path, "trocr_ocr.py", body)
    cmd = f"{sys.executable} {engine}"
    started = time.monotonic()
    result = default_ocr_result(b"a", cmd=cmd)
    assert result.text == "after timeout"
    assert time.monotonic() - started < 10  # killed, not waited out


def test_close_reset_allows_next_poll_to_respawn(tmp_path):
    starts = tmp_path / "starts.txt"
    engine = _write(tmp_path, "trocr_ocr.py", SERVE_ENGINE)
    cmd = f"{sys.executable} {engine} {starts}"
    assert default_ocr_result(b"a", cmd=cmd).text == "read a"
    close_ocr_engine(reset=True)  # end of poll
    assert default_ocr_result(b"b", cmd=cmd).text == "read b"
    assert len(starts.read_text().splitlines()) == 2


def test_trocr_serve_protocol_roundtrip_without_model(monkeypatch):
    """scripts/trocr_ocr.py serve(): one engine, many requests."""
    import importlib.util
    from pathlib import Path
    path = Path(__file__).parent.parent / "scripts" / "trocr_ocr.py"
    spec = importlib.util.spec_from_file_location("trocr_ocr_serve", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    loads = []

    class FakeEngine:
        def __init__(self):
            loads.append(1)

        def recognize(self, data):
            if data == b"bad":
                raise ValueError("boom")
            return {"text": data.decode(), "confidence": 0.9,
                    "alternatives": [], "tokens": [],
                    "weakest_token": None}

    monkeypatch.setattr(mod, "_Engine", FakeEngine)
    import base64
    import io
    requests = "\n".join(json.dumps(
        {"png_b64": base64.b64encode(x).decode()})
        for x in (b"one", b"bad", b"two")) + "\n"
    monkeypatch.setattr(sys, "stdin", io.StringIO(requests))
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    assert mod.serve() == 0
    lines = [json.loads(x) for x in out.getvalue().splitlines()]
    assert loads == [1]  # model loaded once for 3 requests
    assert lines[0]["text"] == "one"
    assert "boom" in lines[1]["error"]  # per-crop error, stays up
    assert lines[2]["text"] == "two"
