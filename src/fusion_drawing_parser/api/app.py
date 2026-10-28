import asyncio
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
from fusion_drawing_parser.clients.callback import CallbackSender
from fusion_drawing_parser.clients.gateway import GatewayOcrClient
from fusion_drawing_parser.clients.identity import IdentityClient
from fusion_drawing_parser.config import AppConfig, load_config
from fusion_drawing_parser.logging_setup import setup_logging
from fusion_drawing_parser.tasks import maintenance
from fusion_drawing_parser.tasks.store import TaskStore
from fusion_drawing_parser.worker import WorkerPool
from fusion_drawing_parser.worker.ocr import OcrClient

logger = logging.getLogger(__name__)

EXEMPT_PATHS = frozenset({"/health", "/ready", "/metrics", "/docs", "/openapi.json", "/redoc"})
TTL_SWEEP_INTERVAL_S = 3600.0


async def readiness_probe() -> bool:
    return True


async def _probe_gateway(cfg: AppConfig) -> dict:
    # cheap dependency peek for /health: 1s budget, never fails the probe —
    # an unreachable gateway is reported, not raised (liveness must stay 200)
    import httpx

    try:
        async with httpx.AsyncClient(timeout=1.0) as client:
            headers = {"Authorization": f"Bearer {cfg.api_key}"} if cfg.api_key else {}
            resp = await client.get(f"{cfg.gateway.base_url.rstrip('/')}/v1/models", headers=headers)
        models = [m.get("id") for m in resp.json().get("data", [])] if resp.status_code == 200 else []
        return {
            "reachable": resp.status_code == 200,
            "status_code": resp.status_code,
            "model": cfg.ocr.model,
            "model_available": cfg.ocr.model in models,
        }
    except Exception as exc:
        logger.warning("health gateway probe failed: %s", exc)
        return {"reachable": False, "error": str(exc), "model": cfg.ocr.model, "model_available": False}


async def _ttl_sweeper(store: TaskStore, cfg: AppConfig) -> None:
    while True:
        try:
            purged = maintenance.purge_expired(store, cfg.data_dir, cfg.task.ttl_days)
            if purged:
                logger.info("ttl sweeper removed %d tasks", purged)
        except Exception:
            logger.exception("ttl sweep failed")
        await asyncio.sleep(TTL_SWEEP_INTERVAL_S)


def build_app(cfg: AppConfig | None = None, ocr: OcrClient | None = None, run_worker: bool = True) -> FastAPI:
    cfg = cfg or load_config()
    setup_logging(cfg)
    identity = IdentityClient(cfg.identity.url)
    logger.info("building fusion-drawing-parser %s, port %s", __version__, cfg.server.port)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.store = TaskStore(cfg.data_dir / "tasks.db")
        sender = CallbackSender(cfg)
        pool = WorkerPool(app.state.store, cfg, ocr=ocr, callback_sender=sender)
        if run_worker:
            pool.start()
            app.state.worker = pool
            if pool.stats()["running"]:
                logger.info("recovered %d active tasks on restart", pool.stats()["running"])
        else:
            app.state.worker = None
        sweeper = asyncio.create_task(_ttl_sweeper(app.state.store, cfg))
        yield
        sweeper.cancel()
        app.state.store.close()
        await close_all()
        logger.info("fusion-drawing-parser shutdown complete")

    app = core_create_app(
        "fusion-drawing-parser",
        version=__version__,
        readiness_probe=readiness_probe,
    )
    # PRD §7: /health must expose version, worker status, gateway connectivity
    # and model availability — richer than fusion-core's liveness-only probe.
    # Replace the core route (first match wins, so drop it before re-adding).
    app.router.routes = [r for r in app.router.routes if getattr(r, "path", "") != "/health"]

    @app.get("/health")
    async def health() -> dict:
        worker = app.state.worker
        gateway = await _probe_gateway(cfg)
        ocr_client = None if worker is None else "gateway" if isinstance(worker.ocr, GatewayOcrClient) else "stub"
        return {
            "service": "fusion-drawing-parser",
            "status": "ok",
            "version": __version__,
            "worker": worker.stats() if worker is not None else None,
            "ocr_client": ocr_client,
            "gateway": gateway,
        }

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

    from fusion_drawing_parser.clients.gateway import GatewayOcrClient
    from fusion_drawing_parser.worker.ocr import OcrClient

    cfg = load_config()
    # #3: process title must carry the product name — bare "Python" in ps is untraceable
    from fusion_core.proc import set_process_title

    set_process_title(f"fusion-drawing-parser serve :{cfg.server.port}")
    ocr: OcrClient | None = None
    if cfg.api_key:
        ocr = GatewayOcrClient(cfg)
        logger.info("gateway OCR client enabled model=%s", cfg.ocr.model)
    else:
        logger.warning("no api key configured, falling back to stub OCR (tasks will produce empty text)")
    app = build_app(cfg, ocr=ocr)
    uvicorn.run(app, host=cfg.server.host, port=cfg.server.port, timeout_graceful_shutdown=30)


if __name__ == "__main__":
    main()
