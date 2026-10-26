import logging
import random
import re
from typing import Any

logger = logging.getLogger(__name__)


def normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


async def self_check(
    slices: list[dict[str, Any]],
    text_chunks: list[dict[str, Any]],
    ocr,
    params: dict[str, Any],
    qa_cfg,
    conf_threshold: float,
) -> dict[str, Any]:
    """M5-3: re-recognize a random sample of slices and compare consistency.

    On failure (consistency < floor), raise the effective confidence threshold
    across the whole file — more chunks get low_confidence flagged — and warn.
    """
    sample_size = qa_cfg.sample_size
    report = {"sampled": 0, "consistency": None, "floor": qa_cfg.consistency_floor, "passed": True}
    if sample_size <= 0 or not slices:
        return report
    first_pass = {c["slice_id"]: c for c in text_chunks}
    sampled = random.sample(slices, min(sample_size, len(slices)))
    matches = 0
    compared = 0
    for sl in sampled:
        text, _conf, _kind = await ocr.recognize(sl, params)
        chunk = first_pass.get(sl["slice_id"])
        if chunk is None:
            continue
        compared += 1
        if normalize_text(text) == normalize_text(chunk["text"]):
            matches += 1
    if compared == 0:
        logger.warning("qa self-check had no comparable chunks, task slices=%d", len(slices))
        return report
    consistency = matches / compared
    report["sampled"] = compared
    report["consistency"] = round(consistency, 3)
    if consistency >= qa_cfg.consistency_floor:
        logger.info("qa self-check passed: consistency=%.3f floor=%.2f", consistency, qa_cfg.consistency_floor)
        return report
    report["passed"] = False
    raised = min(1.0, conf_threshold + (qa_cfg.consistency_floor - consistency))
    flagged = 0
    for chunk in text_chunks:
        if not chunk["low_confidence"] and chunk["ocr_confidence"] < raised:
            chunk["low_confidence"] = True
            flagged += 1
    logger.warning(
        "qa self-check FAILED: consistency=%.3f floor=%.2f — raised threshold %.2f->%.2f, flagged %d more chunks",
        consistency,
        qa_cfg.consistency_floor,
        conf_threshold,
        raised,
        flagged,
    )
    return report
