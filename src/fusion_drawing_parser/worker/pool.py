import asyncio
import logging
from pathlib import Path
from typing import Any

from fusion_drawing_parser import pipeline
from fusion_drawing_parser.tasks import states
from fusion_drawing_parser.tasks.store import TaskStore
from fusion_drawing_parser.worker.ocr import OcrClient

logger = logging.getLogger(__name__)


def _to(store: TaskStore, task_id: str, target: str) -> None:
    task = store.get_task(task_id)
    if task is None or task.status == target:
        return  # resume path: already at this stage
    store.transition(task_id, target)


async def run_task(task_id: str, store: TaskStore, cfg, ocr: OcrClient, callback_sender=None) -> None:
    task = store.get_task(task_id)
    if task is None:
        logger.warning("task vanished, skip id=%s", task_id)
        return
    if task.status == states.DONE:
        return
    source = Path(task.file_path)
    work_dir = cfg.data_dir / "work" / task_id
    params: dict[str, Any] = {
        "dpi": cfg.render.dpi,
        "slice_px": cfg.slice.px,
        "overlap_pct": cfg.slice.overlap_pct,
        "model": cfg.ocr.model,
        "conf_threshold": cfg.ocr.conf_threshold,
    }
    try:
        _to(store, task_id, states.RENDERING)
        result_path: str | None = None
        pages = await asyncio.to_thread(
            pipeline.render_pages, source, work_dir / "pages", cfg.render.dpi, cfg.render.max_pixels
        )

        _to(store, task_id, states.SLICING)
        slices: list[dict[str, Any]] = []
        page_frames: dict[int, dict[str, Any]] = {}
        for page in pages:
            frame_info = await asyncio.to_thread(pipeline.detect_frame, page["path"])
            page_frames[page["page"]] = frame_info
            tables = await asyncio.to_thread(pipeline.detect_table_regions, page["path"], frame_info.get("frame_bbox"))
            page_slices = await asyncio.to_thread(
                pipeline.slice_page, page, work_dir / "slices", cfg.slice.px, cfg.slice.overlap_pct, cfg.render.dpi
            )
            slices += pipeline.classify_slices(page_slices, frame_info, tables)
        _to(store, task_id, states.OCR)
        store.update_progress(task_id, {"stage": "ocr", "slices_total": len(slices), "ocr_done": 0})

        text_chunks: list[dict[str, Any]] = []
        tables: list[dict[str, Any]] = []
        title_bar: dict[str, Any] | None = None
        title_bar_conf = 0.0
        for i, sl in enumerate(slices):
            if sl.get("kind") == "table":
                table_json, conf = await ocr.recognize_table(sl, params)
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
                fields, conf = await ocr.recognize_title_bar(sl, params)
                if fields:
                    title_bar = fields
                    title_bar_conf = conf
            text, conf, kind = await ocr.recognize(sl, params)
            if text:
                text_chunks.append(
                    {
                        "chunk_id": f"chk_{task_id}_{i}",
                        "text": text,
                        "page": sl["page"],
                        "bbox": sl["bbox"],
                        "slice_id": sl["slice_id"],
                        "ocr_confidence": conf,
                        "low_confidence": conf < cfg.ocr.conf_threshold,
                        "kind": kind,
                    }
                )
            if (i + 1) % 10 == 0 or i + 1 == len(slices):
                store.update_progress(task_id, {"stage": "ocr", "slices_total": len(slices), "ocr_done": i + 1})
        qa_report = await pipeline.self_check(
            slices, text_chunks, ocr, params, cfg.qa, cfg.ocr.conf_threshold
        )
        _to(store, task_id, states.ASSEMBLING)

        if title_bar is None:
            if page_frames:
                tb_page = max(page_frames, key=lambda p: page_frames[p].get("frame_bbox") or [0, 0, 0, 0][3])
            else:
                tb_page = None
            frame_info = page_frames.get(tb_page, {}) if page_frames else {}
            title_bar = frame_info.get("title_bar_bbox")
        if title_bar is not None:
            title_bar = {"fields": title_bar, "confidence": title_bar_conf}
        result = pipeline.assemble_result(
            task, params, pages, slices, text_chunks, tables, title_bar=title_bar, qa=qa_report
        )
        result_path = pipeline.write_result(cfg.data_dir, task_id, result)
        store.set_result_path(task_id, str(result_path))
        store.transition(task_id, states.DONE)
        logger.info("task done id=%s pages=%s slices=%s chunks=%s", task_id, len(pages), len(slices), len(text_chunks))
    except Exception as exc:
        logger.exception("task failed id=%s", task_id)
        try:
            store.transition(task_id, states.FAILED, error=[{"code": "PIPELINE_ERROR", "message": str(exc)}])
        except Exception:
            logger.exception("failed to mark task failed id=%s", task_id)
    result_path = store.get_task(task_id).result_path if store.get_task(task_id) else None
    await _notify(callback_sender, store, task_id, result_path, {})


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
        self._sem = asyncio.Semaphore(cfg.worker.concurrency)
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
                    await run_task(task_id, self.store, self.cfg, self.ocr, self.callback_sender)
                finally:
                    self._running.discard(task_id)
                    self._pump()

        self._loop.create_task(_run())

    def _pump(self) -> None:
        if self._loop is None:
            return
        for task_id in self.store.active_task_ids():
            if len(self._running) >= self.cfg.worker.concurrency:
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
        return {"running": len(self._running), "concurrency": self.cfg.worker.concurrency}
