import pytest

from fusion_drawing_parser.config import QaConfig
from fusion_drawing_parser.pipeline import self_check
from fusion_drawing_parser.worker.ocr import OcrClient


class ConsistentOcr(OcrClient):
    async def recognize(self, slice_meta, params):
        return "same text", 0.9, "annotation"


class FlakyOcr(OcrClient):
    async def recognize(self, slice_meta, params):
        return "different text", 0.9, "annotation"


def make_slices(n):
    return [
        {"slice_id": f"slc_0_{i}", "page": 0, "bbox": [0, 0, 10, 10], "slice_path": "", "dpi": 200}
        for i in range(n)
    ]


def make_chunks(slices):
    return [
        {
            "slice_id": sl["slice_id"],
            "text": "same text",
            "ocr_confidence": 0.65,
            "low_confidence": False,
        }
        for sl in slices
    ]


@pytest.mark.asyncio
async def test_self_check_passes_on_consistency():
    slices = make_slices(3)
    chunks = make_chunks(slices)
    qa = await self_check(slices, chunks, ConsistentOcr(), {}, QaConfig(), 0.6)
    assert qa["passed"] is True
    assert qa["consistency"] == 1.0
    assert not any(c["low_confidence"] for c in chunks)


@pytest.mark.asyncio
async def test_self_check_failure_raises_flags():
    slices = make_slices(3)
    chunks = make_chunks(slices)
    qa = await self_check(slices, chunks, FlakyOcr(), {}, QaConfig(sample_size=3), 0.6)
    assert qa["passed"] is False
    assert qa["consistency"] == 0.0
    # all 0.65-conf chunks fall under the raised threshold -> flagged
    assert all(c["low_confidence"] for c in chunks)


@pytest.mark.asyncio
async def test_self_check_skipped_when_sample_size_zero():
    slices = make_slices(2)
    chunks = make_chunks(slices)
    qa = await self_check(slices, chunks, ConsistentOcr(), {}, QaConfig(sample_size=0), 0.6)
    assert qa["sampled"] == 0
    assert qa["passed"] is True
