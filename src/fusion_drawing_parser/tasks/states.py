import logging

logger = logging.getLogger(__name__)

QUEUED = "queued"
RENDERING = "rendering"
SLICING = "slicing"
OCR = "ocr"
ASSEMBLING = "assembling"
DONE = "done"
FAILED = "failed"
CANCELLED = "cancelled"
SUSPENDED = "suspended"

ACTIVE_STATES = {QUEUED, RENDERING, SLICING, OCR, ASSEMBLING, SUSPENDED}
TERMINAL_STATES = {DONE, FAILED, CANCELLED}

TRANSITIONS: dict[str, set[str]] = {
    QUEUED: {RENDERING, CANCELLED, FAILED},
    RENDERING: {SLICING, FAILED, CANCELLED, SUSPENDED},
    SLICING: {OCR, FAILED, CANCELLED, SUSPENDED},
    OCR: {ASSEMBLING, FAILED, CANCELLED, SUSPENDED},
    ASSEMBLING: {DONE, FAILED, CANCELLED, SUSPENDED},
    SUSPENDED: {QUEUED, CANCELLED},
    FAILED: {QUEUED},
    DONE: set(),
    CANCELLED: set(),
}


class InvalidTransition(Exception):
    def __init__(self, task_id: str, current: str, target: str):
        super().__init__(f"task {task_id}: illegal transition {current} -> {target}")
        self.task_id = task_id
        self.current = current
        self.target = target


def can_transition(current: str, target: str) -> bool:
    return target in TRANSITIONS.get(current, set())


def assert_transition(task_id: str, current: str, target: str) -> None:
    if not can_transition(current, target):
        logger.error("illegal transition rejected: task=%s %s -> %s", task_id, current, target)
        raise InvalidTransition(task_id, current, target)
