#!/usr/bin/env python3
"""Generate a running checkbox to-do list PDF in the planner's style.

Matches the kudrykv/latex-yearly-planner dailycal look Sean uses:
same page size (442.2 x 592.44 pt), serif type, thin rules, square
checkboxes (not corner brackets). Each page is a self-contained list
with a week header line, priority column and done-date column, so the
pipeline can later read checkbox state from ink inside the squares.

Usage: python3 scripts/make_todo_pdf.py [out.pdf] [pages]
"""
import sys

import pymupdf

W, H = 442.2, 592.44
MARGIN = 36
BOX = 11          # square checkbox size, pt
ROW = 26          # row height, pt
TOP = 108         # first row baseline area


def page(doc, number, total):
    p = doc.new_page(width=W, height=H)
    # header
    p.insert_text((MARGIN, 44), "To-do list", fontsize=17, fontname="tiro")
    p.insert_text((W - MARGIN - 70, 44), f"{number} / {total}",
                  fontsize=9, fontname="tiro", color=(0.35, 0.35, 0.35))
    p.draw_line((MARGIN, 54), (W - MARGIN, 54), color=(0, 0, 0), width=0.8)
    p.insert_text((MARGIN, 72), "Week of:", fontsize=10, fontname="tiro")
    p.draw_line((MARGIN + 52, 74), (MARGIN + 170, 74),
                color=(0.55, 0.55, 0.55), width=0.5)
    p.insert_text((W - MARGIN - 118, 72), "Carried over from:",
                  fontsize=10, fontname="tiro")
    p.draw_line((W - MARGIN - 38, 74), (W - MARGIN, 74),
                color=(0.55, 0.55, 0.55), width=0.5)
    # column heads
    y = 92
    p.insert_text((MARGIN + BOX + 8, y), "Task", fontsize=8.5,
                  fontname="tiro", color=(0.35, 0.35, 0.35))
    p.insert_text((W - MARGIN - 86, y), "Priority", fontsize=8.5,
                  fontname="tiro", color=(0.35, 0.35, 0.35))
    p.insert_text((W - MARGIN - 38, y), "Done", fontsize=8.5,
                  fontname="tiro", color=(0.35, 0.35, 0.35))
    # rows
    rows = int((H - TOP - 40) // ROW)
    for i in range(rows):
        top = TOP + i * ROW
        base = top + ROW - 7
        # square checkbox
        p.draw_rect(pymupdf.Rect(MARGIN, top + 4, MARGIN + BOX, top + 4 + BOX),
                    color=(0, 0, 0), width=0.8)
        # writing line
        p.draw_line((MARGIN + BOX + 8, base), (W - MARGIN - 96, base),
                    color=(0.65, 0.65, 0.65), width=0.5)
        # priority + done-date mini lines
        p.draw_line((W - MARGIN - 86, base), (W - MARGIN - 48, base),
                    color=(0.65, 0.65, 0.65), width=0.5)
        p.draw_line((W - MARGIN - 38, base), (W - MARGIN, base),
                    color=(0.65, 0.65, 0.65), width=0.5)
    # footer note
    p.insert_text((MARGIN, H - 26),
                  "Tick the square when done. Open items carry to next week.",
                  fontsize=8, fontname="tiro", color=(0.45, 0.45, 0.45))
    return p


def main():
    out = sys.argv[1] if len(sys.argv) > 1 else "examples/todo-list.pdf"
    total = int(sys.argv[2]) if len(sys.argv) > 2 else 52
    doc = pymupdf.open()
    for n in range(1, total + 1):
        page(doc, n, total)
    doc.set_metadata({
        "title": "Running to-do list (checkbox)",
        "author": "Boox-Planner-Sync",
        "subject": "Weekly checkbox to-do list matching the yearly planner style",
    })
    doc.save(out, garbage=4, deflate=True)
    print(f"wrote {out}: {total} pages")


if __name__ == "__main__":
    main()
