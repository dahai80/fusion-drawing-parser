import logging

from fastapi import Request
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

INVALID_PARAM = "INVALID_PARAM"
UNSUPPORTED_TYPE = "UNSUPPORTED_TYPE"
PATH_OUTSIDE_ALLOWLIST = "PATH_OUTSIDE_ALLOWLIST"
AUTH_FAILED = "AUTH_FAILED"
TENANT_MISMATCH = "TENANT_MISMATCH"
TASK_NOT_FOUND = "TASK_NOT_FOUND"
INVALID_STATE = "INVALID_STATE"
RESULT_MISSING = "RESULT_MISSING"
GATEWAY_UNAVAILABLE = "GATEWAY_UNAVAILABLE"
INTERNAL = "INTERNAL"

_STATUS = {
    INVALID_PARAM: 400,
    UNSUPPORTED_TYPE: 400,
    PATH_OUTSIDE_ALLOWLIST: 400,
    AUTH_FAILED: 401,
    TENANT_MISMATCH: 403,
    TASK_NOT_FOUND: 404,
    INVALID_STATE: 409,
    GATEWAY_UNAVAILABLE: 503,
    INTERNAL: 500,
}


class ApiError(Exception):
    def __init__(self, error_code: str, message: str, detail: dict | None = None):
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.detail = detail


def status_for(error_code: str) -> int:
    return _STATUS.get(error_code, 500)


async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
    body = {
        "error_code": exc.error_code,
        "message": exc.message,
        "request_id": getattr(request.state, "request_id", None),
    }
    if exc.detail:
        body["detail"] = exc.detail
    logger.warning("api error %s: %s %s", exc.error_code, exc.message, exc.detail or "")
    return JSONResponse(status_code=status_for(exc.error_code), content=body)
