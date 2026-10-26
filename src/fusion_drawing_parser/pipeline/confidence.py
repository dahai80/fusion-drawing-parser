import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

# PRD §M3-3: confidence cross-validation
BOOST = 0.05  # consensus between overlapping slices raises confidence
PENALTY_MISMATCH = 0.10  # overlapping slices disagree
PENALTY_DIGIT_CONFUSABLE = 0.10  # lookalike characters inside numeric runs
MIN_CONF, MAX_CONF = 0.0, 1.0

_DIGIT_CONFUSABLE = re.compile(r"\d+[OoQqIil]+(?:\d|\b)")  # e.g. "3OO" / "1I0" inside numeric runs
_SPACES = re.compile(r"\s+")


def normalize_text(text: str) -> str:
    return _SPACES.sub("", (text or "").strip()).lower()


def _bbox_overlap_area(a: list, b: list) -> int:
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    return w * h if w > 0 and h > 0 else 0


def _digit_confusable(text: str) -> bool:
    return bool(_DIGIT_CONFUSABLE.search(text or ""))


def cross_validate(text_chunks: list[dict[str, Any]]) -> int:
    """Adjust ocr_confidence in place using two signals (PRD §M3-3):

    1. Overlap consistency: chunks from overlapping slices that agree (normalized
       text equal / containment) confirm each other; disagreements penalize both.
    2. Digit sanity: lookalike characters inside numeric runs ("3OO") penalize.

    Returns the number of chunks whose confidence changed. Callers recompute
    low_confidence flags afterwards.
    """
    if not text_chunks:
        return 0
    adjusted = 0

    # 1. digit sanity pass
    for c in text_chunks:
        if _digit_confusable(c.get("text", "")):
            c["ocr_confidence"] = max(MIN_CONF, c["ocr_confidence"] - PENALTY_DIGIT_CONFUSABLE)
            c.setdefault("qa_flags", []).append("digit_confusable")
            adjusted += 1

    # 2. overlap consistency pass — one verdict per chunk: any disagreeing
    # overlapping read penalizes once; otherwise agreeing pairs confirm once
    by_page: dict[int, list[dict[str, Any]]] = {}
    for c in text_chunks:
        by_page.setdefault(c.get("page", 0), []).append(c)
    for page_chunks in by_page.values():
        for c in page_chunks:
            has_mismatch = False
            has_consensus = False
            for other in page_chunks:
                if other is c:
                    continue
                if _bbox_overlap_area(c["bbox"], other["bbox"]) <= 0:
                    continue
                tc, to = normalize_text(c["text"]), normalize_text(other["text"])
                if not tc or not to:
                    continue
                if tc == to or tc in to or to in tc:
                    has_consensus = True
                else:
                    has_mismatch = True
            if has_mismatch:
                # contradictory evidence outweighs any consensus
                c["ocr_confidence"] = max(MIN_CONF, c["ocr_confidence"] - PENALTY_MISMATCH)
                c.setdefault("qa_flags", []).append("overlap_mismatch")
                adjusted += 1
            elif has_consensus:
                c["ocr_confidence"] = min(MAX_CONF, c["ocr_confidence"] + BOOST)
                c.setdefault("qa_flags", []).append("overlap_consensus")
                adjusted += 1

    if adjusted:
        logger.info("confidence cross-validation adjusted %d chunks", adjusted)
    return adjusted


def refresh_low_confidence(text_chunks: list[dict[str, Any]], conf_threshold: float) -> None:
    """Recompute low_confidence flags after cross-validation adjustments."""
    for c in text_chunks:
        c["low_confidence"] = c["ocr_confidence"] < conf_threshold
