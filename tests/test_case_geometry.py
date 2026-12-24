"""Case from ink geometry vs the OCR sentence-case prior.

Sean's evidence: block capitals TASK TASK TASK read back as
"Task task task". Synthetic letter rects model the geometry:
capitals span cap line (y=100) to baseline (y=114), x-height
letters sit at y=106.5..114, descenders drop to y=121,
ascenders are cap-height but narrow.
"""
import pymupdf

from boox_planner_sync.casegeom import restore_case
from boox_planner_sync.ocr import ocr_ink_rect_result
from boox_planner_sync.wordrank import rerank_text

CAP = (9, 100, 114)        # width, top, bottom
X = (8, 106.5, 114)
DESC = (8, 106.5, 121)
ASC = (3, 100, 114)        # l stem
TEE = (6, 100, 114)        # t ascender + crossbar
APOS = (2, 100, 103)
DOT = (2.5, 112, 114)


def _word(x, specs):
    rects = []
    for width, top, bottom in specs:
        rects.append(pymupdf.Rect(x, top, x + width, bottom))
        x += width + 3
    return rects, x - 3


def _line(words, x=100):
    rects = []
    for specs in words:
        word_rects, end = _word(x, specs)
        rects += word_rects
        x = end + 10
    return rects


TASK = [CAP] * 4


def test_task_block_caps_override_sentence_case():
    rects = _line([TASK, TASK, TASK])
    assert restore_case("Task task task", rects) == "TASK TASK TASK"


def test_lone_task_word():
    assert restore_case("Task", _line([TASK])) == "TASK"


def test_lets_capital_l_only():
    rects = _line([[CAP, X, TEE, APOS, X]])
    assert restore_case("let's", rects) == "Let's"
    assert restore_case("Let's", rects) == "Let's"


def test_poop_capital_p_only():
    rects = _line([[CAP, X, X, DESC]])
    assert restore_case("poop", rects) == "Poop"
    assert restore_case("Poop", rects) == "Poop"


def test_mixed_line_caps_word_among_lowercase():
    rects = _line([[X, X, ASC, ASC], TASK, [X, X, X]])
    assert restore_case("call task now", rects) == "call TASK now"


def test_all_caps_email_signal_restored_and_protected():
    specs = [CAP] * 4 + [(12, 100, 114)] + [CAP] * 7 + [DOT] \
        + [CAP] * 3
    rects = _line([specs])
    assert restore_case("Sean@example.com", rects) == \
        "SEAN@EXAMPLE.COM"
    # Dictionary rerank must not undo it: ALL-CAPS cores skip.
    assert rerank_text("SEAN@EXAMPLE.COM") == "SEAN@EXAMPLE.COM"
    assert rerank_text("TASK TASK") == "TASK TASK"


def test_lowercase_x_height_line_not_uppercased():
    # Uniform height but no cap reference and engine read it
    # lowercase: "now go" is not "NOW GO".
    rects = _line([[X, X, X], [X, X]])
    assert restore_case("now go", rects) == "now go"


def test_tall_narrow_lowercase_not_uppercased():
    # till: t + i (dot over stem) + l + l, all cap-height,
    # none capital-wide.
    rects = _line([[TEE, X, ASC, ASC]])
    # i dot above its stem, same x-range: merge into one cluster
    stem = rects[1]
    rects.append(pymupdf.Rect(stem.x0, 100, stem.x1, 102.5))
    assert restore_case("till", rects) == "till"


def test_cursive_word_clusters_refuse():
    # One connected stroke per word: no per-letter evidence.
    rects = [pymupdf.Rect(100, 100, 145, 114),
             pymupdf.Rect(155, 100, 200, 114),
             pymupdf.Rect(210, 100, 255, 114)]
    assert restore_case("Task task task", rects) == "Task task task"


def test_never_lowercases_engine_caps():
    # Geometry looks x-height, engine said caps: the ALL-CAPS
    # signal is protected, never downgraded.
    rects = _line([[X, X, X]])
    assert restore_case("SAP", rects) == "SAP"


def test_disabled_and_no_geometry_passthrough():
    rects = _line([TASK])
    assert restore_case("Task", rects,
                        env={"BPS_OCR_CASE_GEOMETRY": "off"}) == "Task"
    assert restore_case("Task", []) == "Task"
    assert restore_case("123", rects) == "123"
    assert restore_case(None, rects) is None


def test_ocr_funnel_restores_case_from_page_ink():
    doc = pymupdf.open()
    page = doc.new_page(width=442, height=592)
    for r in _line([TASK, TASK, TASK]):
        page.add_rect_annot(r).update()
    res = ocr_ink_rect_result(
        page, pymupdf.Rect(90, 90, 320, 125),
        ocr_fn=lambda png: "Task task task")
    assert res.text == "TASK TASK TASK"
    assert res.case_restored is True
    assert res.report()["case_restored"] is True
