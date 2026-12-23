"""Build small, flattened per-day extract PDFs.

Pages are rendered to grayscale images and embedded in a fresh PDF, so an
extract carries no planner vector resources, no BOOX annotation objects,
and renders identically everywhere.
"""

from __future__ import annotations

from pathlib import Path

import pymupdf

EXTRACT_DPI = 150


def windows_unique_name(name: str, taken: set[str]) -> str:
    """Claim *name* in *taken*, Windows-style on collision.

    Duplicates are allowed; a date alone is not a unique
    identifier. The first output keeps ``2027-12-31.pdf``, the
    next distinct output wanting that name gets
    ``2027-12-31 (1).pdf``, then `` (2)``, and so on. The claimed
    name is added to *taken*."""
    if name not in taken:
        taken.add(name)
        return name
    stem, dot, suffix = name.rpartition(".")
    if not dot or not stem:
        stem, suffix = name, ""
    n = 1
    while True:
        candidate = f"{stem} ({n}).{suffix}" if suffix else f"{stem} ({n})"
        if candidate not in taken:
            taken.add(candidate)
            return candidate
        n += 1


def unique_output_path(path: Path, taken: set[Path]) -> Path:
    """Claim *path* among this run's outputs, Windows-style.

    Collision scope is one run's distinct outputs: a later poll
    revising the same day overwrites its own previous extract/ICS
    (same identity, SEQUENCE bump), it does not mint `` (1)``,
    `` (2)`` forever."""
    names = {p.name for p in taken if p.parent == path.parent}
    claimed = path.with_name(windows_unique_name(path.name, names))
    taken.add(claimed)
    return claimed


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
