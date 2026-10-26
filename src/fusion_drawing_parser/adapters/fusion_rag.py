import logging
from typing import Any

logger = logging.getLogger(__name__)


def to_fusion_rag_ingest(result: dict[str, Any], kb_id: str, base_url: str = "") -> dict[str, Any]:
    """Convert a schema-v1 result into a fusion-rag ingest payload (issue dahai80/fusion-rag#85).

    Metadata fields (page_no / ocr_confidence / slice_ref) follow the issue-85 contract;
    fusion-rag persists them as optional chunk metadata and surfaces them in /ask citations.
    """
    task_id = result.get("task_id", "")
    documents = []
    for chunk in result.get("text_chunks", []):
        if not chunk.get("text"):
            continue
        slice_ref = None
        if chunk.get("slice_id"):
            slice_ref = {
                "task_id": task_id,
                "slice_id": chunk["slice_id"],
                "url": f"{base_url}/v1/tasks/{task_id}/slices/{chunk['slice_id']}" if base_url else "",
            }
        documents.append(
            {
                "text": chunk["text"],
                "metadata": {
                    "source_task_id": task_id,
                    "page_no": chunk.get("page"),
                    "bbox": chunk.get("bbox"),
                    "ocr_confidence": chunk.get("ocr_confidence"),
                    "low_confidence": chunk.get("low_confidence", False),
                    "kind": chunk.get("kind", "annotation"),
                    "slice_ref": slice_ref,
                },
            }
        )
    for table in result.get("tables", []):
        tj = table.get("table_json") or {}
        header = tj.get("header") or []
        rows = tj.get("rows") or []
        linearized = " | ".join(str(c) for c in header)
        for row in rows:
            linearized += "\n" + " | ".join("null" if c is None else str(c) for c in row)
        if not linearized.strip(" |\n"):
            continue
        documents.append(
            {
                "text": linearized,
                "metadata": {
                    "source_task_id": task_id,
                    "page_no": table.get("page"),
                    "bbox": table.get("bbox"),
                    "ocr_confidence": table.get("ocr_confidence"),
                    "low_confidence": (table.get("ocr_confidence") or 0)
                    < result.get("params", {}).get("conf_threshold", 0.6),
                    "kind": "table",
                    "table_id": table.get("table_id"),
                },
            }
        )
    payload = {
        "kb_id": kb_id,
        "source": {
            "file_name": (result.get("source") or {}).get("file_name"),
            "sha256": (result.get("source") or {}).get("sha256"),
            "parser": "fusion-drawing-parser",
            "schema_version": result.get("schema_version"),
        },
        "documents": documents,
    }
    logger.info("fusion-rag ingest payload built: kb=%s docs=%d (task=%s)", kb_id, len(documents), task_id)
    return payload
