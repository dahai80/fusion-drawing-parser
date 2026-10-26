import json
import logging
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fusion_drawing_parser.tasks import states

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
  task_id     TEXT PRIMARY KEY,
  tenant_id   TEXT NOT NULL,
  file_path   TEXT NOT NULL,
  file_name   TEXT,
  file_type   TEXT,
  sha256      TEXT,
  params_json TEXT NOT NULL,
  status      TEXT NOT NULL,
  progress    TEXT NOT NULL DEFAULT '{}',
  callback_url TEXT,
  error_json  TEXT,
  result_path TEXT,
  created_at  REAL NOT NULL,
  updated_at  REAL NOT NULL,
  finished_at REAL
);
CREATE INDEX IF NOT EXISTS idx_tasks_tenant ON tasks(tenant_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE TABLE IF NOT EXISTS checkpoints (
  task_id    TEXT NOT NULL,
  stage      TEXT NOT NULL,
  page       INTEGER NOT NULL,
  key        TEXT NOT NULL,
  state_json TEXT NOT NULL,
  PRIMARY KEY (task_id, stage, page, key)
);
"""


@dataclass
class TaskRow:
    task_id: str
    tenant_id: str
    file_path: str
    file_name: str | None
    file_type: str | None
    sha256: str | None
    params: dict[str, Any]
    status: str
    progress: dict[str, Any]
    callback_url: str | None
    error: list[dict[str, Any]] | None
    result_path: str | None
    created_at: float
    updated_at: float
    finished_at: float | None


def _row_to_task(row: sqlite3.Row) -> TaskRow:
    return TaskRow(
        task_id=row["task_id"],
        tenant_id=row["tenant_id"],
        file_path=row["file_path"],
        file_name=row["file_name"],
        file_type=row["file_type"],
        sha256=row["sha256"],
        params=json.loads(row["params_json"]),
        status=row["status"],
        progress=json.loads(row["progress"]),
        callback_url=row["callback_url"],
        error=json.loads(row["error_json"]) if row["error_json"] else None,
        result_path=row["result_path"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        finished_at=row["finished_at"],
    )


class TaskStore:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()
        logger.info("task store ready: %s", db_path)

    def close(self) -> None:
        self._conn.close()

    def _exec(self, sql: str, params: tuple = ()) -> None:
        with self._conn:
            self._conn.execute(sql, params)

    def create_task(
        self,
        task_id: str,
        tenant_id: str,
        file_path: str,
        file_name: str,
        file_type: str,
        params: dict[str, Any],
        callback_url: str | None,
    ) -> TaskRow:
        now = time.time()
        self._exec(
            "INSERT INTO tasks (task_id, tenant_id, file_path, file_name, file_type, params_json,"
            " status, callback_url, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                task_id,
                tenant_id,
                file_path,
                file_name,
                file_type,
                json.dumps(params),
                states.QUEUED,
                callback_url,
                now,
                now,
            ),
        )
        logger.info("task created: %s tenant=%s file=%s", task_id, tenant_id, file_name)
        return self.get_task(task_id, tenant_id)  # type: ignore[return-value]

    def get_task(self, task_id: str, tenant_id: str | None = None) -> TaskRow | None:
        sql = "SELECT * FROM tasks WHERE task_id = ?"
        params: tuple = (task_id,)
        if tenant_id is not None:
            sql += " AND tenant_id = ?"
            params = (task_id, tenant_id)
        row = self._conn.execute(sql, params).fetchone()
        return _row_to_task(row) if row else None

    def list_tasks(self, tenant_id: str, status: str | None = None, limit: int = 50, offset: int = 0) -> list[TaskRow]:
        sql = "SELECT * FROM tasks WHERE tenant_id = ?"
        params: list[Any] = [tenant_id]
        if status:
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY created_at DESC LIMIT ? OFFSET ?"
        params += [limit, offset]
        return [_row_to_task(r) for r in self._conn.execute(sql, tuple(params)).fetchall()]

    def count_tasks(self, tenant_id: str, status: str | None = None) -> int:
        sql = "SELECT COUNT(*) AS n FROM tasks WHERE tenant_id = ?"
        params: list[Any] = [tenant_id]
        if status:
            sql += " AND status = ?"
            params.append(status)
        row = self._conn.execute(sql, tuple(params)).fetchone()
        return int(row["n"])

    def transition(self, task_id: str, target: str, error: list[dict[str, Any]] | None = None) -> TaskRow | None:
        task = self.get_task(task_id)
        if task is None:
            logger.error("transition on missing task: %s", task_id)
            return None
        states.assert_transition(task.task_id, task.status, target)
        now = time.time()
        finished = now if target in states.TERMINAL_STATES else None
        self._exec(
            "UPDATE tasks SET status = ?, error_json = ?, updated_at = ?, finished_at = COALESCE(?, finished_at)"
            " WHERE task_id = ?",
            (
                target,
                json.dumps(error) if error is not None else None,
                now,
                finished,
                task_id,
            ),
        )
        logger.info("task %s -> %s", task_id, target)
        return self.get_task(task_id)

    def update_progress(self, task_id: str, progress: dict[str, Any]) -> None:
        self._exec(
            "UPDATE tasks SET progress = ?, updated_at = ? WHERE task_id = ?",
            (json.dumps(progress), time.time(), task_id),
        )

    def set_result_path(self, task_id: str, result_path: str) -> None:
        self._exec(
            "UPDATE tasks SET result_path = ?, updated_at = ? WHERE task_id = ?",
            (result_path, time.time(), task_id),
        )

    def active_task_ids(self) -> list[str]:
        placeholders = ",".join("?" * len(states.ACTIVE_STATES))
        rows = self._conn.execute(
            f"SELECT task_id FROM tasks WHERE status IN ({placeholders})",  # noqa: S608
            tuple(states.ACTIVE_STATES),
        ).fetchall()
        return [r["task_id"] for r in rows]

    def queued_task_ids(self) -> list[str]:
        """Dispatchable tasks only (QUEUED) — SUSPENDED waits for its backoff requeue."""
        rows = self._conn.execute("SELECT task_id FROM tasks WHERE status = ?", (states.QUEUED,)).fetchall()
        return [r["task_id"] for r in rows]

    def set_checkpoint(self, task_id: str, stage: str, page: int, key: str, state: dict[str, Any]) -> None:
        self._exec(
            "INSERT OR REPLACE INTO checkpoints (task_id, stage, page, key, state_json) VALUES (?,?,?,?,?)",
            (task_id, stage, page, key, json.dumps(state)),
        )

    def get_checkpoints(self, task_id: str, stage: str) -> dict[tuple[int, str], dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT page, key, state_json FROM checkpoints WHERE task_id = ? AND stage = ?", (task_id, stage)
        ).fetchall()
        return {(r["page"], r["key"]): json.loads(r["state_json"]) for r in rows}

    def finished_before(self, cutoff: float) -> list[str]:
        rows = self._conn.execute(
            "SELECT task_id FROM tasks WHERE finished_at IS NOT NULL AND finished_at < ?",
            (cutoff,),
        ).fetchall()
        return [r["task_id"] for r in rows]

    def delete_task_artifacts(self, task_id: str) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM checkpoints WHERE task_id = ?", (task_id,))
            self._conn.execute("DELETE FROM tasks WHERE task_id = ?", (task_id,))
        logger.info("task artifacts deleted: %s", task_id)
