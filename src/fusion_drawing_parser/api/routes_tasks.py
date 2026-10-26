import json
import logging
import re
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, PlainTextResponse
from fusion_core.tenant import TenantContext
from pydantic import BaseModel, Field

from fusion_drawing_parser.adapters import review
from fusion_drawing_parser.api import deps, errors
from fusion_drawing_parser.tasks import ids, states
from fusion_drawing_parser.tasks.store import TaskStore

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1")

SUPPORTED_EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg", ".tiff", ".tif"}
MAX_FILE_BYTES = 500 * 1024 * 1024  # PRD §M1-1: single file <= 500MB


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


# PRD §7: whitelisted per-request overrides; anything else is a 400
_PARAM_TYPES: dict[str, tuple[type, ...]] = {
    "dpi": (int,),
    "slice_px": (int,),
    "overlap_pct": (int, float),
    "model": (str,),
    "conf_threshold": (int, float),
    "cloud_fallback": (bool,),
}


def _validate_params(params: Any) -> dict[str, Any]:
    if not isinstance(params, dict):
        raise errors.ApiError(errors.INVALID_PARAM, "params must be a JSON object")
    unknown = set(params) - set(_PARAM_TYPES)
    if unknown:
        raise errors.ApiError(
            errors.INVALID_PARAM, f"unknown params: {sorted(unknown)}", detail={"allowed": sorted(_PARAM_TYPES)}
        )
    for key, value in params.items():
        if key == "model":
            if not isinstance(value, str) or not value.strip():
                raise errors.ApiError(errors.INVALID_PARAM, f"params.{key} must be a non-empty string")
            continue
        if isinstance(value, bool) and bool not in _PARAM_TYPES[key]:
            raise errors.ApiError(
                errors.INVALID_PARAM, f"params.{key} must be {_PARAM_TYPES[key][0].__name__}, got bool"
            )
        if not isinstance(value, _PARAM_TYPES[key]):
            raise errors.ApiError(
                errors.INVALID_PARAM, f"params.{key} must be one of {[t.__name__ for t in _PARAM_TYPES[key]]}"
            )
        if key in ("dpi", "slice_px") and value <= 0:
            raise errors.ApiError(errors.INVALID_PARAM, f"params.{key} must be positive")
        if key == "overlap_pct" and not 0 <= float(value) < 100:
            raise errors.ApiError(errors.INVALID_PARAM, "params.overlap_pct must be in [0, 100)")
        if key == "conf_threshold" and not 0 <= float(value) <= 1:
            raise errors.ApiError(errors.INVALID_PARAM, "params.conf_threshold must be in [0, 1]")
    return dict(params)


def _validate_file_path(cfg, raw: str) -> Path:
    if not cfg.allowed_input_dirs:
        raise errors.ApiError(errors.PATH_OUTSIDE_ALLOWLIST, "no input directories configured, path input disabled")
    path = Path(raw).expanduser()
    try:
        resolved = path.resolve()
    except OSError as exc:
        raise errors.ApiError(errors.INVALID_PARAM, f"invalid file path: {exc}") from exc
    for root in cfg.allowed_input_dirs:
        if resolved == root.resolve() or root.resolve() in resolved.parents:
            try:
                size = resolved.stat().st_size
            except OSError as exc:
                raise errors.ApiError(errors.INVALID_PARAM, f"cannot stat file: {exc}") from exc
            if size > MAX_FILE_BYTES:
                raise errors.ApiError(
                    errors.INVALID_PARAM,
                    f"file too large: {size} bytes (max {MAX_FILE_BYTES})",
                    detail={"max_bytes": MAX_FILE_BYTES},
                )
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
    request: Request,
    tenant: TenantContext = Depends(deps.get_tenant),
    store: TaskStore = Depends(deps.get_store),
) -> ParseResponse:
    cfg = deps.get_config(request)
    content_type = request.headers.get("content-type", "")
    if content_type.startswith("multipart/form-data"):
        return await _parse_multipart(request, tenant, store, cfg)
    try:
        raw = await request.json()
        body = ParseRequest.model_validate(raw)
    except Exception as exc:
        raise errors.ApiError(errors.INVALID_PARAM, f"invalid request body: {exc}") from exc
    if not body.file_path:
        raise errors.ApiError(errors.INVALID_PARAM, "file_path required")
    path = _validate_file_path(cfg, body.file_path)
    params = _validate_params(body.params)
    return _enqueue(
        store, request, tenant, str(path), path.name, path.suffix.lower().lstrip("."), params, body.callback_url
    )


@router.post("/parse/batch")
async def parse_batch(
    body: dict[str, Any],
    request: Request,
    tenant: TenantContext = Depends(deps.get_tenant),
    store: TaskStore = Depends(deps.get_store),
) -> dict[str, Any]:
    """PRD §M1-1 batch mode: up to 100 files per call, per-file error tolerance."""
    cfg = deps.get_config(request)
    file_paths = body.get("file_paths")
    if not isinstance(file_paths, list) or not file_paths:
        raise errors.ApiError(errors.INVALID_PARAM, "file_paths (non-empty list) required")
    if len(file_paths) > 100:
        raise errors.ApiError(errors.INVALID_PARAM, "batch limited to 100 files")
    params = _validate_params(body.get("params") or {})
    callback_url = body.get("callback_url")
    results: list[dict[str, Any]] = []
    accepted = 0
    for raw in file_paths:
        try:
            path = _validate_file_path(cfg, str(raw))
            task_id = ids.new_id("tsk")
            store.create_task(
                task_id=task_id,
                tenant_id=tenant.tenant_id,
                file_path=str(path),
                file_name=path.name,
                file_type=path.suffix.lower().lstrip("."),
                params=params,
                callback_url=callback_url,
            )
            worker = deps.get_worker(request)
            if worker is not None:
                worker.submit(task_id)
            results.append({"file_path": str(raw), "task_id": task_id, "status": states.QUEUED})
            accepted += 1
        except errors.ApiError as exc:
            results.append({"file_path": str(raw), "error_code": exc.error_code, "message": exc.message})
    return {"accepted": accepted, "submitted": len(file_paths), "results": results}


async def _parse_multipart(request: Request, tenant: TenantContext, store: TaskStore, cfg) -> ParseResponse:
    form = await request.form()
    upload = form.get("file")
    if upload is None or isinstance(upload, str):
        raise errors.ApiError(errors.INVALID_PARAM, "multipart input requires a 'file' part")
    name = Path(upload.filename or "").name
    if not name or Path(name).suffix.lower() not in SUPPORTED_EXTENSIONS:
        raise errors.ApiError(
            errors.UNSUPPORTED_TYPE,
            f"unsupported file type: {Path(name).suffix or '<none>'}",
            detail={"supported": sorted(SUPPORTED_EXTENSIONS)},
        )
    raw_callback = form.get("callback_url")
    callback_url = raw_callback if isinstance(raw_callback, str) and raw_callback else None
    params: dict[str, Any] = {}
    raw_params = form.get("params")
    if isinstance(raw_params, str) and raw_params:
        try:
            params = json.loads(raw_params)
        except json.JSONDecodeError as exc:
            raise errors.ApiError(errors.INVALID_PARAM, f"params must be JSON: {exc}") from exc
    params = _validate_params(params)
    task_id = ids.new_id("tsk")
    staging = cfg.data_dir / "uploads" / task_id
    staging.mkdir(parents=True, exist_ok=True)
    dest = staging / name
    written = 0
    with open(dest, "wb") as out:
        while chunk := await upload.read(1 << 20):
            written += len(chunk)
            if written > MAX_FILE_BYTES:
                raise errors.ApiError(
                    errors.INVALID_PARAM,
                    f"file too large (max {MAX_FILE_BYTES} bytes)",
                    detail={"max_bytes": MAX_FILE_BYTES},
                )
            out.write(chunk)
    logger.info("upload staged: %s (%d bytes) task=%s", dest, written, task_id)
    return _enqueue(
        store, request, tenant, str(dest), name, Path(name).suffix.lower().lstrip("."), params, callback_url, task_id
    )


def _enqueue(
    store: TaskStore,
    request: Request,
    tenant: TenantContext,
    file_path: str,
    file_name: str,
    file_type: str,
    params: dict[str, Any],
    callback_url: str | None,
    task_id: str | None = None,
) -> ParseResponse:
    task_id = task_id or ids.new_id("tsk")
    store.create_task(
        task_id=task_id,
        tenant_id=tenant.tenant_id,
        file_path=file_path,
        file_name=file_name,
        file_type=file_type,
        params=params,
        callback_url=callback_url,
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
    total = store.count_tasks(tenant.tenant_id, status=status)
    return TaskListResponse(tasks=[_to_status(t) for t in rows], total=total)


@router.get("/tasks/{task_id}/slices/{slice_id}")
async def get_slice(
    task_id: str,
    slice_id: str,
    request: Request,
    tenant: TenantContext = Depends(deps.get_tenant),
):
    task = await deps.get_task_or_404(request, tenant, task_id)
    if not re.fullmatch(r"slc_\d+_\d+", slice_id):
        raise errors.ApiError(errors.INVALID_PARAM, f"malformed slice id: {slice_id}")
    if task.status not in (states.OCR, states.ASSEMBLING, states.DONE):
        raise errors.ApiError(errors.INVALID_STATE, f"slices unavailable in status {task.status}")
    cfg = deps.get_config(request)
    page, idx = slice_id.removeprefix("slc_").split("_", 1)
    slice_path = cfg.data_dir / "slices" / task_id / f"p{page}_s{idx}.png"
    if not slice_path.exists():
        raise errors.ApiError(errors.TASK_NOT_FOUND, "slice not found")
    return FileResponse(slice_path, media_type="image/png", headers={"Cache-Control": "immutable"})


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


@router.get("/tasks/{task_id}/review.csv")
async def get_review_csv(
    task_id: str,
    request: Request,
    tenant: TenantContext = Depends(deps.get_tenant),
) -> PlainTextResponse:
    task = await deps.get_task_or_404(request, tenant, task_id)
    if task.status != states.DONE:
        raise errors.ApiError(errors.INVALID_STATE, f"task status is {task.status}, review list not ready")
    if not task.result_path or not Path(task.result_path).exists():
        raise errors.ApiError(errors.RESULT_MISSING, "result file missing")
    result = json.loads(Path(task.result_path).read_text())
    csv_text = review.review_csv(result)
    return PlainTextResponse(
        csv_text, media_type="text/csv", headers={"Content-Disposition": f"attachment; filename=review-{task_id}.csv"}
    )


@router.post("/tasks/{task_id}/retry", response_model=TaskStatusResponse)
async def retry_task(
    task_id: str,
    request: Request,
    tenant: TenantContext = Depends(deps.get_tenant),
) -> TaskStatusResponse:
    task = await deps.get_task_or_404(request, tenant, task_id)
    if task.status not in (states.FAILED, states.CANCELLED, states.SUSPENDED):
        raise errors.ApiError(errors.INVALID_STATE, f"retry not allowed from status {task.status}")
    store = deps.get_store(request)
    updated = store.transition(task_id, states.QUEUED)
    # QUEUED alone never wakes an idle pool — re-dispatch explicitly
    worker = deps.get_worker(request)
    if worker is not None:
        worker.submit(task_id)
    return _to_status(updated)


@router.delete("/tasks/{task_id}", response_model=TaskStatusResponse)
async def delete_task(
    task_id: str,
    request: Request,
    tenant: TenantContext = Depends(deps.get_tenant),
) -> TaskStatusResponse:
    task = await deps.get_task_or_404(request, tenant, task_id)
    store = deps.get_store(request)
    cfg = deps.get_config(request)
    if task.status in states.TERMINAL_STATES:
        store.delete_task_artifacts(task_id)
        from fusion_drawing_parser.tasks.maintenance import purge_task_files

        purge_task_files(cfg.data_dir, task_id)
        return _to_status(task)
    updated = store.transition(task_id, states.CANCELLED)
    return _to_status(updated)
