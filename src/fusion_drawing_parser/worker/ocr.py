import logging
from typing import Any

logger = logging.getLogger(__name__)


class OcrClient:
    """M1 stub: produces no text. M2 replaces this with a gateway-backed VLM client (PRD §M3)."""

    async def recognize(self, slice_meta: dict[str, Any], params: dict[str, Any]) -> tuple[str, float, str]:
        return "", 1.0, "annotation"

    async def recognize_table(self, slice_meta: dict[str, Any], params: dict[str, Any]) -> tuple[dict | None, float]:
        """M3 hook: extract structured table from a table-region slice. None = not a table."""
        return None, 0.0

    async def recognize_title_bar(
        self, slice_meta: dict[str, Any], params: dict[str, Any]
    ) -> tuple[dict | None, float]:
        """M3 hook: structured title-bar fields {project_name, drawing_no, version}."""
        return None, 0.0
