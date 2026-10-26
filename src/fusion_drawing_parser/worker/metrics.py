import logging
import time
from typing import Any

from prometheus_client import Counter, Histogram

logger = logging.getLogger(__name__)

# PRD §8-4: observability — task lifecycle counters + per-stage durations
TASKS_TOTAL = Counter(
    "parser_tasks_total",
    "Parsing tasks by terminal status",
    ["status"],
)
STAGE_DURATION = Histogram(
    "parser_stage_duration_seconds",
    "Seconds spent per pipeline stage",
    ["stage"],
    buckets=(0.1, 0.5, 1, 5, 10, 30, 60, 120, 300, 600, 1800, 3600),
)


class StageTimer:
    """Records a stage duration into the parser_stage_duration_seconds histogram."""

    def __init__(self, stage: str):
        self.stage = stage
        self.elapsed_ms: int = 0

    def __enter__(self) -> "StageTimer":
        self._start = time.monotonic()
        return self

    def __exit__(self, *_exc) -> None:
        self.elapsed_ms = int((time.monotonic() - self._start) * 1000)
        STAGE_DURATION.labels(stage=self.stage).observe(self.elapsed_ms / 1000)


def record_terminal_status(status: str) -> None:
    TASKS_TOTAL.labels(status=status).inc()


def snapshot() -> dict[str, Any]:
    """Best-effort current values for logs (tests); /metrics serves the registry."""
    return {"tasks_total": {s: TASKS_TOTAL.labels(status=s)._value.get() for s in ("done", "failed", "cancelled")}}
