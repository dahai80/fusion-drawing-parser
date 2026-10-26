import csv
import io
import logging
from typing import Any

logger = logging.getLogger(__name__)

REVIEW_COLUMNS = [
    "task_id",
    "chunk_id",
    "page",
    "bbox",
    "slice_id",
    "ocr_confidence",
    "kind",
    "text",
]


def low_confidence_rows(result: dict[str, Any]) -> list[dict[str, Any]]:
    """PRD §M5-2: chunks below the confidence threshold, for human review worklists."""
    task_id = result.get("task_id", "")
    rows = []
    for chunk in result.get("text_chunks", []):
        if not chunk.get("low_confidence"):
            continue
        rows.append(
            {
                "task_id": task_id,
                "chunk_id": chunk.get("chunk_id", ""),
                "page": chunk.get("page", ""),
                "bbox": " ".join(str(v) for v in chunk.get("bbox", [])),
                "slice_id": chunk.get("slice_id", ""),
                "ocr_confidence": chunk.get("ocr_confidence", ""),
                "kind": chunk.get("kind", ""),
                "text": chunk.get("text", ""),
            }
        )
    logger.info("review rows: %d low-confidence chunks (task=%s)", len(rows), task_id)
    return rows


def review_csv(result: dict[str, Any]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=REVIEW_COLUMNS)
    writer.writeheader()
    for row in low_confidence_rows(result):
        writer.writerow(row)
    return buf.getvalue()
