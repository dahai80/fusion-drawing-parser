import logging
import shutil
import time
from pathlib import Path

from fusion_drawing_parser.tasks.store import TaskStore

logger = logging.getLogger(__name__)


def expired_terminal_task_ids(store: TaskStore, ttl_days: int) -> list[str]:
    cutoff = time.time() - ttl_days * 86400
    return store.finished_before(cutoff)


def purge_task_files(data_dir: Path, task_id: str) -> None:
    removed = []
    work = data_dir / "work" / task_id
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
        removed.append(str(work))
    slices = data_dir / "slices" / task_id
    if slices.exists():
        shutil.rmtree(slices, ignore_errors=True)
        removed.append(str(slices))
    upload = data_dir / "uploads" / task_id
    if upload.exists():
        shutil.rmtree(upload, ignore_errors=True)
        removed.append(str(upload))
    result = data_dir / "results" / f"{task_id}.json"
    if result.exists():
        result.unlink()
        removed.append(str(result))
    if removed:
        logger.info("purged %d paths for task %s", len(removed), task_id)


def purge_expired(store: TaskStore, data_dir: Path, ttl_days: int) -> int:
    ids = expired_terminal_task_ids(store, ttl_days)
    for task_id in ids:
        purge_task_files(data_dir, task_id)
        store.delete_task_artifacts(task_id)
    if ids:
        logger.info("ttl purge: %d expired tasks removed (ttl=%dd)", len(ids), ttl_days)
    return len(ids)
