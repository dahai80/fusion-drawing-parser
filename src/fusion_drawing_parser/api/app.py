import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import PlainTextResponse
from fusion_core.http import create_app as core_create_app
from fusion_core.http_client import close_all
from fusion_core.tenant import install_tenant_middleware
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from fusion_drawing_parser import __version__
from fusion_drawing_parser.api import errors
from fusion_drawing_parser.api.routes_tasks import router as tasks_router
from fusion_drawing_parser.clients.identity import IdentityClient
from fusion_drawing_parser.config import AppConfig, load_config
from fusion_drawing_parser.logging_setup import setup_logging
from fusion_drawing_parser.tasks.store import TaskStore
from fusion_drawing_parser.worker import WorkerPool
from fusion_drawing_parser.worker.ocr import OcrClient

logger = logging.getLogger(__name__)

EXEMPT_PATHS = frozenset({"/health", "/ready", "/metrics", "/docs", "/openapi.json", "/redoc"})


async def readiness_probe() -> bool:
    return True


def build_app(cfg: AppConfig | None = None, ocr: OcrClient | None = None, run_worker: bool = True) -> FastAPI:
    cfg = cfg or load_config()
    setup_logging(cfg)
    identity = IdentityClient(cfg.identity.url)
    logger.info("building fusion-drawing-parser %s, port %s", __version__, cfg.server.port)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.store = TaskStore(cfg.data_dir / "tasks.db")
        pool = WorkerPool(app.state.store, cfg, ocr=ocr)
        if run_worker:
            pool.start()
            app.state.worker = pool
            if pool.stats()["running"]:
                logger.info("recovered %d active tasks on restart", pool.stats()["running"])
        else:
            app.state.worker = None
        yield
        app.state.store.close()
        await close_all()
        logger.info("fusion-drawing-parser shutdown complete")

    app = core_create_app(
        "fusion-drawing-parser",
        version=__version__,
        readiness_probe=readiness_probe,
    )
    app.router.lifespan_context = lifespan
    app.state.config = cfg
    app.state.identity_client = identity
    install_tenant_middleware(
        app,
        exempt_paths=EXEMPT_PATHS,
        verify_jwt=identity.verify,
    )
    app.include_router(tasks_router)
    app.add_exception_handler(errors.ApiError, errors.api_error_handler)

    @app.get("/metrics", response_class=PlainTextResponse)
    async def metrics() -> PlainTextResponse:
        return PlainTextResponse(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    return app


def main() -> None:
    import uvicorn

    cfg = load_config()
    app = build_app(cfg)
    uvicorn.run(app, host=cfg.server.host, port=cfg.server.port, timeout_graceful_shutdown=30)


if __name__ == "__main__":
    main()
