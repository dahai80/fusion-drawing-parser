import logging
from typing import Any

logger = logging.getLogger(__name__)


class OcrClient:
    """M1 stub: produces no text. M2 replaces this with a gateway-backed VLM client (PRD §M3)."""

    async def recognize(self, slice_meta: dict[str, Any], params: dict[str, Any]) -> tuple[str, float, str]:
        return "", 1.0, "annotation"
