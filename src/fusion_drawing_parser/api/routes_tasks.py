import json
import logging
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Request
from fusion_core.tenant import TenantContext
from pydantic import BaseModel, Field

from fusion_drawing_parser.api import deps, errors
from fusion_drawing_parser.tasks import ids, states
from fusion_drawing_parser.tasks.store import TaskStore

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1")

SUPPORTED_EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg", ".tiff", ".tif"}


class ParseRequest(BaseModel):
    file_path: str | None = None
    callback_url: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)


class ParseResponse(BaseModel):
    task_id: str
    status: str


class TaskStatusResponse(BaseModel):
    task_id: str
    status: str
    progress: dict[str, Any]
    file_name: str | None = None
    created_at: float
    finished_at: float | None = None
    errors: list[dict[str, Any]] | None = None


class TaskListResponse(BaseModel):
    tasks: list[TaskStatusResponse]
    total: int


def _validate_file_path(cfg, raw: str) -> Path:
    if not cfg.allowed_input_dirs:
        raise errors.ApiError(
            errors.PATH_OUTSIDE_ALLOWLIST, "no input directories configured, path input disabled"
        )
    path = Path(raw).expanduser()
    try:
        resolved = path.resolve()
    except OSError as exc:
        raise errors.ApiError(errors.INVALID_PARAM, f"invalid file path: {exc}") from exc
    for root in cfg.allowed_input_dirs:
        if resolved == root.resolve() or root.resolve() in resolved.parents:
            if resolved.suffix.lower() in SUPPORTED_EXTENSIONS:
                return resolved
            raise errors.ApiError(
                errors.UNSUPPORTED_TYPE,
                f"unsupported file type: {resolved.suffix or '<none>'}",
                detail={"supported": sorted(SUPPORTED_EXTENSIONS)},
            )
    raise errors.ApiError(errors.PATH_OUTSIDE_ALLOWLIST, "file path outside allowed input directories")


@router.post("/parse", response_model=ParseResponse)
async def parse(
    body: ParseRequest,
    request: Request,
    tenant: TenantContext = Depends(deps.get_tenant),
    store: TaskStore = Depends(deps.get_store),
) -> ParseResponse:
    cfg = deps.get_config(request)
    if not body.file_path:
        raise errors.ApiError(errors.INVALID_PARAM, "file_path required (multipart upload lands in M1)")
    path = _validate_file_path(cfg, body.file_path)
    task_id = ids.new_id("tsk")
    store.create_task(
        task_id=task_id,
        tenant_id=tenant.tenant_id,
        file_path=str(path),
        file_name=path.name,
        file_type=path.suffix.lower().lstrip("."),
        params=body.params,
        callback_url=body.callback_url,
    )
    worker = deps.get_worker(request)
    if worker is not None:
        worker.submit(task_id)
    return ParseResponse(task_id=task_id, status=states.QUEUED)


def _to_status(task) -> TaskStatusResponse:
    return TaskStatusResponse(
        task_id=task.task_id,
        status=task.status,
        progress=task.progress,
        file_name=task.file_name,
        created_at=task.created_at,
        finished_at=task.finished_at,
        errors=task.error,
    )


@router.get("/tasks/{task_id}", response_model=TaskStatusResponse)
async def get_task(
    task_id: str,
    request: Request,
    tenant: TenantContext = Depends(deps.get_tenant),
) -> TaskStatusResponse:
    task = await deps.get_task_or_404(request, tenant, task_id)
    return _to_status(task)


@router.get("/tasks", response_model=TaskListResponse)
async def list_tasks(
    request: Request,
    tenant: TenantContext = Depends(deps.get_tenant),
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> TaskListResponse:
    if status and status not in states.TRANSITIONS:
        raise errors.ApiError(errors.INVALID_PARAM, f"unknown status filter: {status}")
    store = deps.get_store(request)
    rows = store.list_tasks(tenant.tenant_id, status=status, limit=limit, offset=offset)
    return TaskListResponse(tasks=[_to_status(t) for t in rows], total=len(rows))


@router.get("/tasks/{task_id}/result")
async def get_result(
    task_id: str,
    request: Request,
    tenant: TenantContext = Depends(deps.get_tenant),
) -> dict[str, Any]:
    task = await deps.get_task_or_404(request, tenant, task_id)
    if task.status != states.DONE:
        raise errors.ApiError(errors.INVALID_STATE, f"task status is {task.status}, result not ready")
    if not task.result_path or not Path(task.result_path).exists():
        raise errors.ApiError(errors.RESULT_MISSING, "result file missing")
    return json.loads(Path(task.result_path).read_text())


@router.post("/tasks/{task_id}/retry", response_model=TaskStatusResponse)
async def retry_task(
    task_id: str,
    request: Request,
    tenant: TenantContext = Depends(deps.get_tenant),
) -> TaskStatusResponse:
    task = await deps.get_task_or_404(request, tenant, task_id)
    if task.status not in (states.FAILED, states.CANCELLED):
        raise errors.ApiError(
            errors.INVALID_STATE, f"retry not allowed from status {task.status}"
        )
    store = deps.get_store(request)
    updated = store.transition(task_id, states.QUEUED)
    return _to_status(updated)


@router.delete("/tasks/{task_id}", response_model=TaskStatusResponse)
async def delete_task(
    task_id: str,
    request: Request,
    tenant: TenantContext = Depends(deps.get_tenant),
) -> TaskStatusResponse:
    task = await deps.get_task_or_404(request, tenant, task_id)
    store = deps.get_store(request)
    if task.status in states.TERMINAL_STATES:
        store.delete_task_artifacts(task_id)
        return _to_status(task)
    updated = store.transition(task_id, states.CANCELLED)
    return _to_status(updated)
