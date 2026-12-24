#!/usr/bin/env python3
"""Handwriting OCR engine for boox-planner-sync, using TrOCR.

Reads a PNG crop on stdin, prints one JSON object on stdout --
{"text", "confidence", "alternatives": [{"text", "confidence"}]}
-- the BPS_OCR_CMD contract (plain text from other engines is
still accepted). Confidence is exp(beam sequence score), the
length-normalised sequence probability; alternatives are the
runner-up beams. Set BPS_TROCR_PLAIN=1 for plain text only. Uses microsoft/trocr-base-handwritten by
default (override with BPS_TROCR_MODEL); the model downloads from
Hugging Face on first run (~1.5 GB with torch) and is cached after.

Install:  .venv/bin/pip install -e ".[trocr]"
Use:      BPS_OCR_CMD=".venv/bin/python scripts/trocr_ocr.py"

Note: the model loads per invocation, so each block costs a few
seconds of startup. Fine for a poller; a persistent server can come
later if it ever matters.
"""

from __future__ import annotations

import io
import json
import math
import os
import sys


def main() -> int:
    data = sys.stdin.buffer.read()
    if not data:
        return 1
    try:
        from PIL import Image
        from transformers import TrOCRProcessor, VisionEncoderDecoderModel
    except ImportError as exc:
        print(f"trocr_ocr: missing dependency: {exc}", file=sys.stderr)
        print('install with: .venv/bin/pip install -e ".[trocr]"', file=sys.stderr)
        return 1

    model_name = os.environ.get("BPS_TROCR_MODEL", "microsoft/trocr-base-handwritten")
    image = Image.open(io.BytesIO(data)).convert("RGB")
    processor = TrOCRProcessor.from_pretrained(model_name)
    model = VisionEncoderDecoderModel.from_pretrained(model_name)
    pixel_values = processor(images=image, return_tensors="pt").pixel_values
    beams = max(1, int(os.environ.get("BPS_TROCR_BEAMS") or 4))
    try:
        out = model.generate(
            pixel_values, max_new_tokens=64, num_beams=beams,
            num_return_sequences=min(3, beams),
            output_scores=True, return_dict_in_generate=True)
        texts = processor.batch_decode(out.sequences,
                                       skip_special_tokens=True)
        scores = getattr(out, "sequences_scores", None)
        confs = ([max(0.0, min(1.0, math.exp(float(x))))
                  for x in scores] if scores is not None
                 else [None] * len(texts))
    except Exception:
        # Older transformers / model without beam scores: plain path.
        generated = model.generate(pixel_values, max_new_tokens=64)
        texts = processor.batch_decode(generated,
                                       skip_special_tokens=True)
        confs = [None] * len(texts)
    readings = [(" ".join(t.split()), c)
                for t, c in zip(texts, confs) if t.split()]
    if not readings:
        print(json.dumps({"text": "", "confidence": None,
                          "alternatives": []}))
        return 0
    if os.environ.get("BPS_TROCR_PLAIN") in ("1", "on", "true"):
        print(readings[0][0])
        return 0
    print(json.dumps({
        "text": readings[0][0], "confidence": readings[0][1],
        "alternatives": [{"text": t, "confidence": c}
                         for t, c in readings[1:]],
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
