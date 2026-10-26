import pytest

from fusion_drawing_parser.pipeline import cross_validate, refresh_low_confidence


def _chunk(text, bbox, conf, page=0):
    return {"chunk_id": text[:6], "text": text, "page": page, "bbox": bbox, "slice_id": "s", "ocr_confidence": conf}


def test_consensus_boosts_overlapping_agreeing_chunks():
    a = _chunk("beam KL-5 300x600", [0, 0, 800, 600], 0.7)
    b = _chunk("beam KL-5 300x600", [600, 0, 1400, 600], 0.7)  # overlap band, same text
    changed = cross_validate([a, b])
    assert changed >= 1
    assert a["ocr_confidence"] == pytest.approx(0.75)
    assert b["ocr_confidence"] == pytest.approx(0.75)
    assert "overlap_consensus" in a["qa_flags"]


def test_mismatch_penalizes_overlapping_disagreeing_chunks():
    a = _chunk("beam KL-5 300x600", [0, 0, 800, 600], 0.9)
    b = _chunk("column C-1 400x400", [600, 0, 1400, 600], 0.9)  # overlap, different text
    cross_validate([a, b])
    assert a["ocr_confidence"] == pytest.approx(0.8)
    assert b["ocr_confidence"] == pytest.approx(0.8)
    assert "overlap_mismatch" in a["qa_flags"]


def test_digit_confusable_penalized():
    c = _chunk("rebar 3OO mm spacing", [0, 0, 100, 100], 0.9)
    cross_validate([c])
    assert c["ocr_confidence"] == pytest.approx(0.8)
    assert "digit_confusable" in c["qa_flags"]


def test_refresh_low_confidence_recomputes_flags():
    chunks = [{"ocr_confidence": 0.55, "low_confidence": False}]
    refresh_low_confidence(chunks, 0.6)
    assert chunks[0]["low_confidence"] is True


def test_non_overlapping_chunks_untouched():
    a = _chunk("alpha note", [0, 0, 100, 100], 0.5)
    b = _chunk("beta note", [5000, 5000, 5100, 5100], 0.5)
    cross_validate([a, b])
    assert a["ocr_confidence"] == 0.5
    assert b["ocr_confidence"] == 0.5
