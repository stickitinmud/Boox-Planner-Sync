"""Dictionary confidence reranking: rerank, never gate."""
from boox_planner_sync.wordrank import rerank_text, word_confidence


def test_near_miss_words_reranked():
    assert rerank_text("meting at noon") == "meeting at noon"
    assert rerank_text("send emial") == "send email"
    assert rerank_text("ca11 Steve") == "call Steve"
    assert rerank_text("Meting") == "Meeting"


def test_unknown_words_pass_through_not_gated():
    # Names, abbreviations, numbers, plus/t titles: untouched,
    # never dropped or blanked for lacking a dictionary entry.
    assert rerank_text("Zebra quantum Xyzzy") == "Zebra quantum Xyzzy"
    assert rerank_text("+123") == "+123"
    assert rerank_text("t 123") == "t 123"
    assert rerank_text("123 456") == "123 456"
    assert rerank_text("SAP ABAP UBL") == "SAP ABAP UBL"


def test_ambiguous_near_miss_unchanged():
    # San -> can/man/pan/... no unique winner, leave it alone.
    assert rerank_text("San 11") == "San 11"


def test_punctuation_and_case_preserved():
    assert rerank_text("Meting, please.") == "Meeting, please."


def test_german_words_reranked():
    assert rerank_text("besprechug morgen") == "besprechung morgen"


def test_dictionary_off_switch():
    assert rerank_text("meting", env={"BPS_OCR_DICTIONARY": "off"}) == "meting"


def test_extra_wordlist(tmp_path):
    wl = tmp_path / "words.txt"
    wl.write_text("flurbo\n")
    assert rerank_text("flurbi", env={"BPS_OCR_WORDLIST": str(wl)}) == "flurbo"
    # Missing wordlist file: no error, bundled list still works.
    assert rerank_text("meting",
                       env={"BPS_OCR_WORDLIST": "/nonexistent/words"}) \
        == "meeting"


def test_confidence_is_informational():
    assert word_confidence("meeting") == 1.0
    assert 0.0 < word_confidence("meting") < 1.0
    assert word_confidence("123") == 0.5
