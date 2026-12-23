#!/usr/bin/env python3
"""Handwriting OCR engine for boox-planner-sync, using TrOCR.

Reads a PNG crop on stdin, prints recognised text on stdout -- the
BPS_OCR_CMD contract. Uses microsoft/trocr-base-handwritten by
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
        print('install with: .venv/bin/pip install -e ".[trocr]"',
              file=sys.stderr)
        return 1

    model_name = os.environ.get(
        "BPS_TROCR_MODEL", "microsoft/trocr-base-handwritten"
    )
    image = Image.open(io.BytesIO(data)).convert("RGB")
    processor = TrOCRProcessor.from_pretrained(model_name)
    model = VisionEncoderDecoderModel.from_pretrained(model_name)
    pixel_values = processor(images=image, return_tensors="pt").pixel_values
    generated = model.generate(pixel_values, max_new_tokens=64)
    text = processor.batch_decode(generated, skip_special_tokens=True)[0]
    print(" ".join(text.split()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
