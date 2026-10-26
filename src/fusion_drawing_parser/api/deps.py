import logging

from fastapi import Request
from fusion_core.tenant import TenantContext, current

from fusion_drawing_parser.api import errors
from fusion_drawing_parser.tasks.store import TaskRow, TaskStore

logger = logging.getLogger(__name__)


def get_tenant(request: Request) -> TenantContext:
    ctx = current()
    if ctx is None:
        raise errors.ApiError(errors.AUTH_FAILED, "missing tenant context")
    return ctx


def get_store(request: Request) -> TaskStore:
    return request.app.state.store


def get_config(request: Request):
    return request.app.state.config


def get_worker(request: Request):
    return getattr(request.app.state, "worker", None)


async def get_task_or_404(request: Request, tenant: TenantContext, task_id: str) -> TaskRow:
    store = get_store(request)
    task = store.get_task(task_id, tenant_id=tenant.tenant_id)
    if task is None:
        raise errors.ApiError(errors.TASK_NOT_FOUND, "task not found")
    return task
