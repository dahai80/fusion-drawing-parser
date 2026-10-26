import asyncio
import logging
import time
from pathlib import Path
from typing import Any

from fusion_drawing_parser import pipeline
from fusion_drawing_parser.clients.gateway import PROMPT_VERSION, GatewayOcrError
from fusion_drawing_parser.tasks import states
from fusion_drawing_parser.tasks.store import TaskStore
from fusion_drawing_parser.worker import metrics
from fusion_drawing_parser.worker.ocr import OcrClient

logger = logging.getLogger(__name__)


def _to(store: TaskStore, task_id: str, target: str) -> None:
    task = store.get_task(task_id)
    if task is None or task.status == target:
        return  # resume path: already at this stage
    store.transition(task_id, target)


def _cancelled(store: TaskStore, task_id: str) -> bool:
    # PRD §7 DELETE: a running task cancelled via the API must stop doing work
    # at the next stage/slice checkpoint instead of grinding on to completion
    task = store.get_task(task_id)
    return task is not None and task.status == states.CANCELLED


class _TaskCancelled(Exception):
    pass


async def run_task(task_id: str, store: TaskStore, cfg, ocr: OcrClient, callback_sender=None, pool=None) -> None:
    task = store.get_task(task_id)
    if task is None:
        logger.warning("task vanished, skip id=%s", task_id)
        return
    if task.status == states.DONE:
        return
    if task.status == states.SUSPENDED:
        # awaiting backoff requeue; recover() re-drives it on restart
        logger.info("task %s is suspended, skipping dispatch", task_id)
        return
    source = Path(task.file_path)
    work_dir = cfg.data_dir / "work" / task_id
    # PRD §7: per-request params override config defaults (validated at the API layer)
    overrides = task.params or {}
    params: dict[str, Any] = {
        "dpi": overrides.get("dpi", cfg.render.dpi),
        "slice_px": overrides.get("slice_px", cfg.slice.px),
        "overlap_pct": overrides.get("overlap_pct", cfg.slice.overlap_pct),
        "model": overrides.get("model", cfg.ocr.model),
        "conf_threshold": overrides.get("conf_threshold", cfg.ocr.conf_threshold),
        "cloud_fallback": overrides.get("cloud_fallback", cfg.ocr.cloud_fallback),
        "prompt_version": PROMPT_VERSION,
    }
    conf_threshold = params["conf_threshold"]
    try:
        started = time.monotonic()
        stage_ms: dict[str, int] = {}
        _to(store, task_id, states.RENDERING)
        result_path: str | None = None
        with metrics.StageTimer("render") as t_render:
            pages = await asyncio.to_thread(
                pipeline.render_pages, source, work_dir / "pages", params["dpi"], cfg.render.max_pixels
            )
        stage_ms["render"] = t_render.elapsed_ms
        if _cancelled(store, task_id):
            raise _TaskCancelled()

        _to(store, task_id, states.SLICING)
        slices: list[dict[str, Any]] = []
        page_frames: dict[int, dict[str, Any]] = {}
        errors: list[dict[str, Any]] = []
        with metrics.StageTimer("slice") as t_slice:
            for page in pages:
                try:
                    frame_info = await asyncio.to_thread(pipeline.detect_frame, page["path"])
                    page_frames[page["page"]] = frame_info
                    tables = await asyncio.to_thread(
                        pipeline.detect_table_regions, page["path"], frame_info.get("frame_bbox")
                    )
                    page_slices = await asyncio.to_thread(
                        pipeline.slice_page,
                        page,
                        cfg.data_dir / "slices" / task_id,
                        params["slice_px"],
                        params["overlap_pct"],
                        params["dpi"],
                    )
                    slices += pipeline.classify_slices(page_slices, frame_info, tables)
                except Exception as page_exc:
                    # PRD §5: page-level failures are recorded, not fatal to the whole file
                    logger.warning("page %d failed, recorded to errors: %s", page["page"], page_exc)
                    errors.append({"page": page["page"], "stage": "slicing", "message": str(page_exc)})
        stage_ms["slice"] = t_slice.elapsed_ms
        _to(store, task_id, states.OCR)
        store.update_progress(task_id, {"stage": "ocr", "slices_total": len(slices), "ocr_done": 0})

        text_chunks: list[dict[str, Any]] = []
        tables: list[dict[str, Any]] = []
        title_bar: dict[str, Any] | None = None
        with metrics.StageTimer("ocr") as t_ocr:
            for i, sl in enumerate(slices):
                if _cancelled(store, task_id):
                    raise _TaskCancelled()
                if sl.get("kind") == "table":
                    try:
                        table_json, conf = await ocr.recognize_table(sl, params)
                    except Exception as slice_exc:
                        logger.warning("table slice %s failed: %s", sl["slice_id"], slice_exc)
                        errors.append(
                            {"page": sl["page"], "stage": "ocr", "slice_id": sl["slice_id"], "message": str(slice_exc)}
                        )
                        table_json, conf = None, 0.0
                    if table_json:
                        tables.append(
                            {
                                "table_id": f"tbl_{task_id}_{i}",
                                "page": sl["page"],
                                "bbox": sl["bbox"],
                                "table_json": table_json,
                                "ocr_confidence": conf,
                            }
                        )
                elif sl.get("kind") == "title_bar" and title_bar is None:
                    try:
                        fields, conf = await ocr.recognize_title_bar(sl, params)
                    except Exception as slice_exc:
                        logger.warning("title-bar slice %s failed: %s", sl["slice_id"], slice_exc)
                        errors.append(
                            {"page": sl["page"], "stage": "ocr", "slice_id": sl["slice_id"], "message": str(slice_exc)}
                        )
                        fields, conf = None, 0.0
                    if fields:
                        title_bar = {"fields": fields, "confidence": conf, "bbox": sl["bbox"], "source": "ocr"}
                try:
                    text, conf, kind = await ocr.recognize(sl, params)
                except Exception as slice_exc:
                    logger.warning("ocr slice %s failed: %s", sl["slice_id"], slice_exc)
                    errors.append(
                        {"page": sl["page"], "stage": "ocr", "slice_id": sl["slice_id"], "message": str(slice_exc)}
                    )
                    continue
                if text:
                    text_chunks.append(
                        {
                            "chunk_id": f"chk_{task_id}_{i}",
                            "text": text,
                            "page": sl["page"],
                            "bbox": sl["bbox"],
                            "slice_id": sl["slice_id"],
                            "ocr_confidence": conf,
                            "low_confidence": conf < conf_threshold,
                            "kind": kind,
                        }
                    )
                if (i + 1) % 10 == 0 or i + 1 == len(slices):
                    store.update_progress(task_id, {"stage": "ocr", "slices_total": len(slices), "ocr_done": i + 1})
        stage_ms["ocr"] = t_ocr.elapsed_ms
        # PRD §M3-3: cross-validate confidences before QA self-check
        pipeline.cross_validate(text_chunks)
        pipeline.refresh_low_confidence(text_chunks, conf_threshold)
        qa_report = await pipeline.self_check(slices, text_chunks, ocr, params, cfg.qa, conf_threshold)
        if _cancelled(store, task_id):
            raise _TaskCancelled()
        _to(store, task_id, states.ASSEMBLING)

        if title_bar is None:
            # heuristic fallback: no OCR-extracted fields, expose the title-bar region only
            if page_frames:
                tb_page = max(page_frames, key=lambda p: page_frames[p].get("frame_bbox") or [0, 0, 0, 0][3])
            else:
                tb_page = None
            frame_info = page_frames.get(tb_page, {}) if page_frames else {}
            tb_bbox = frame_info.get("title_bar_bbox")
            if tb_bbox is not None:
                title_bar = {"fields": None, "confidence": 0.0, "bbox": tb_bbox, "source": "heuristic"}
        with metrics.StageTimer("assemble") as t_assemble:
            result = pipeline.assemble_result(
                task,
                params,
                pages,
                slices,
                text_chunks,
                tables,
                title_bar=title_bar,
                qa=qa_report,
                duration_ms=int((time.monotonic() - started) * 1000),
                stage_ms=stage_ms,
                errors=errors,
            )
        stage_ms["assemble"] = t_assemble.elapsed_ms
        result["stats"]["stage_ms"] = stage_ms
        result_path = pipeline.write_result(cfg.data_dir, task_id, result)
        logger.info(
            "task stage timings id=%s render=%dms slice=%dms ocr=%dms assemble=%dms",
            task_id,
            stage_ms.get("render", 0),
            stage_ms.get("slice", 0),
            stage_ms.get("ocr", 0),
            stage_ms["assemble"],
        )
        store.set_result_path(task_id, str(result_path))
        store.transition(task_id, states.DONE)
        metrics.record_terminal_status(states.DONE)
        logger.info("task done id=%s pages=%s slices=%s chunks=%s", task_id, len(pages), len(slices), len(text_chunks))
    except _TaskCancelled:
        # DELETE moved the task to CANCELLED; drop it without touching state.
        # No callback: the API caller already knows (they issued the DELETE).
        logger.info("task %s cancelled mid-pipeline, work abandoned", task_id)
        return
    except GatewayOcrError as exc:
        # PRD §12-6: gateway/MLX unavailable (incl. cold-start 502) suspends the task
        # instead of failing it — it re-enters QUEUED after a backoff and resumes
        # from cached stage artifacts.
        logger.warning("task %s suspended (gateway unavailable): %s", task_id, exc)
        try:
            store.transition(task_id, states.SUSPENDED, error=[{"code": "GATEWAY_UNAVAILABLE", "message": str(exc)}])
        except Exception:
            logger.exception("failed to suspend task id=%s", task_id)
        _schedule_resume(store, task_id, pool)
    except Exception as exc:
        logger.exception("task failed id=%s", task_id)
        try:
            store.transition(task_id, states.FAILED, error=[{"code": "PIPELINE_ERROR", "message": str(exc)}])
            metrics.record_terminal_status(states.FAILED)
        except Exception:
            logger.exception("failed to mark task failed id=%s", task_id)
    result_path = store.get_task(task_id).result_path if store.get_task(task_id) else None
    await _notify(callback_sender, store, task_id, result_path, {})


SUSPEND_BACKOFF_S = 30.0


def _schedule_resume(store: TaskStore, task_id: str, pool=None, delay_s: float | None = None) -> None:
    """Re-queue a suspended task after a backoff so it resumes when the gateway is back."""

    async def _requeue():
        await asyncio.sleep(SUSPEND_BACKOFF_S if delay_s is None else delay_s)
        task = store.get_task(task_id)
        if task is not None and task.status == states.SUSPENDED:
            store.transition(task_id, states.QUEUED)
            logger.info("suspended task re-queued id=%s", task_id)
            # a QUEUED row alone never wakes an idle pool — nudge the pump
            if pool is not None:
                pool.submit(task_id)

    asyncio.get_running_loop().create_task(_requeue())


async def _notify(callback_sender, store: TaskStore, task_id: str, result_path: str | None, stats: dict) -> None:
    if callback_sender is None:
        return
    task = store.get_task(task_id)
    if task is None or not task.callback_url:
        return
    result_url = f"/v1/tasks/{task_id}/result"
    try:
        from fusion_drawing_parser.clients.callback import stats_from_result

        if not stats and result_path:
            stats = stats_from_result(result_path)
        delivered = await callback_sender.send(task, stats, result_url)
        if not delivered:
            logger.warning("callback not delivered, task=%s (task status unchanged)", task_id)
    except Exception:
        logger.exception("callback dispatch crashed, task=%s", task_id)


class WorkerPool:
    """Consumes queued tasks with bounded concurrency; recovers active tasks on startup.

    Stage-level resume: render/slice artifacts are cached on disk by deterministic path,
    so a re-entered task skips already-rendered pages and already-cut slices.
    """

    def __init__(self, store: TaskStore, cfg, ocr: OcrClient | None = None, callback_sender=None):
        self.store = store
        self.cfg = cfg
        self.ocr = ocr or OcrClient()
        self.callback_sender = callback_sender
        # PRD §M2-5: clamp concurrency by the render memory budget. Peak per worker ≈
        # page RGB + working slices ≈ 3x max_pixels bytes; keep 2x headroom.
        per_worker_bytes = max(1, cfg.render.max_pixels * 3 * 3)
        budget_bytes = cfg.render.mem_limit_gb * 1_000_000_000
        mem_cap = max(1, int(budget_bytes / per_worker_bytes))
        self.concurrency = max(1, min(cfg.worker.concurrency, mem_cap))
        if self.concurrency < cfg.worker.concurrency:
            logger.info(
                "worker concurrency clamped %d -> %d by mem_limit (%.1fGB, max_pixels=%d)",
                cfg.worker.concurrency,
                self.concurrency,
                cfg.render.mem_limit_gb,
                cfg.render.max_pixels,
            )
        self._sem = asyncio.Semaphore(self.concurrency)
        self._running: set[str] = set()
        self._loop: asyncio.AbstractEventLoop | None = None

    def recover(self) -> int:
        for task_id in self.store.active_task_ids():
            self._spawn(task_id)
        logger.info("worker recovery: %d active tasks", len(self._running))
        return len(self._running)

    def _spawn(self, task_id: str) -> None:
        if task_id in self._running or self._loop is None:
            return
        self._running.add(task_id)

        async def _run():
            async with self._sem:
                try:
                    await run_task(task_id, self.store, self.cfg, self.ocr, self.callback_sender, self)
                finally:
                    self._running.discard(task_id)
                    self._pump()

        self._loop.create_task(_run())

    def _pump(self) -> None:
        if self._loop is None:
            return
        # only QUEUED is dispatchable at runtime; SUSPENDED tasks wait for the
        # backoff requeue (PRD §12-6) and are re-driven by recover() on restart
        for task_id in self.store.queued_task_ids():
            if len(self._running) >= self.concurrency:
                return
            self._spawn(task_id)

    def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self.recover()
        self._pump()

    def submit(self, task_id: str) -> None:
        if self._loop is not None:
            self._loop.call_soon(self._pump)

    def stats(self) -> dict[str, int]:
        return {"running": len(self._running), "concurrency": self.concurrency}
