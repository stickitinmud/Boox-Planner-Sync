"""Build small, flattened per-day extract PDFs.

Pages are rendered to grayscale images and embedded in a fresh PDF, so an
extract carries no planner vector resources, no BOOX annotation objects,
and renders identically everywhere.
"""

from __future__ import annotations

from pathlib import Path

import pymupdf

EXTRACT_DPI = 150


def build_extract(
    doc: pymupdf.Document,
    page_numbers: list[int],
    out_path: Path,
    redactions: dict[int, list] | None = None,
) -> Path:
    """Flattened extract; *redactions* maps page number -> rects
    (page coordinates) painted white, e.g. personal bracket rows
    masked out of a work extract."""
    out = pymupdf.open()
    for num in page_numbers:
        page = doc[num]
        pix = page.get_pixmap(dpi=EXTRACT_DPI, colorspace=pymupdf.csGRAY)
        img = pix.tobytes("jpeg", jpg_quality=80)
        new_page = out.new_page(width=page.rect.width, height=page.rect.height)
        new_page.insert_image(new_page.rect, stream=img)
        for rect in (redactions or {}).get(num, []):
            new_page.draw_rect(rect, color=(1, 1, 1), fill=(1, 1, 1))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out.save(out_path, garbage=4, deflate=True)
    out.close()
    return out_path
