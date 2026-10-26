import asyncio

import pytest
from conftest import TENANT_A

from fusion_drawing_parser.clients.gateway import GatewayOcrError
from fusion_drawing_parser.config import AppConfig, ServerConfig
from fusion_drawing_parser.tasks import states
from fusion_drawing_parser.tasks.store import TaskStore
from fusion_drawing_parser.worker import pool as pool_module
from fusion_drawing_parser.worker.ocr import OcrClient


class GatewayDownOcr(OcrClient):
    async def recognize(self, slice_meta, params):
        raise GatewayOcrError("gateway 502 beyond cold-start deadline 300s")


def make_pdf(path):
    import fitz

    doc = fitz.open()
    page = doc.new_page(width=800, height=600)
    page.insert_text((60, 60), "beam KL-5", fontsize=14)
    doc.save(path)
    doc.close()


@pytest.fixture()
def env(tmp_path):
    input_dir = tmp_path / "inputs"
    input_dir.mkdir()
    return AppConfig(server=ServerConfig(port=11491), data_dir=tmp_path / "data", allowed_input_dirs=[input_dir])


async def test_gateway_failure_suspends_then_requeues(env, monkeypatch):
    monkeypatch.setattr(pool_module, "SUSPEND_BACKOFF_S", 0.2)
    store = TaskStore(env.data_dir / "tasks.db")
    pdf = env.allowed_input_dirs[0] / "d.pdf"
    make_pdf(pdf)
    task_row = store.create_task(
        task_id="tsk_suspend01",
        tenant_id=TENANT_A,
        file_path=str(pdf),
        file_name="d.pdf",
        file_type="pdf",
        params={},
        callback_url=None,
    )
    task_id = task_row.task_id
    # fast-path recovery also re-drives suspended tasks on startup
    recovered_seen = []
    original_spawn = pool_module.WorkerPool._spawn

    def counting_spawn(self, task_id):
        recovered_seen.append(task_id)
        return original_spawn(self, task_id)

    monkeypatch.setattr(pool_module.WorkerPool, "_spawn", counting_spawn)
    pool = pool_module.WorkerPool(store, env, ocr=GatewayDownOcr())
    pool.start()
    await asyncio.sleep(0.6)
    task = store.get_task(task_id)
    # oscillates suspended -> queued -> re-run (rendering/ocr) -> suspended while
    # the gateway is down; never FAILED or terminal. The requeue must re-drive the
    # pool: >= 2 spawns proves the pump was nudged after the backoff (regression:
    # a QUEUED row alone never re-dispatched).
    assert task.status in states.ACTIVE_STATES, task.status
    assert recovered_seen.count(task_id) >= 2, recovered_seen
    store.close()


def test_manual_retry_from_suspended(tmp_path):
    # issue #2: operators need a "gateway is back, retry now" lever — the 30s
    # backoff timer belongs to the suspending process and dies with it.
    from fastapi.testclient import TestClient
    from test_worker_e2e import FakeOcr, _mount, make_pdf, wait_done

    from fusion_drawing_parser.api.app import build_app

    input_dir = tmp_path / "inputs"
    input_dir.mkdir()
    make_pdf(input_dir / "d.pdf")
    cfg = AppConfig(server=ServerConfig(port=11491), data_dir=tmp_path / "data", allowed_input_dirs=[input_dir])
    app = build_app(cfg, ocr=FakeOcr(), run_worker=True)
    _mount(app)
    with TestClient(app) as client:
        headers = {"Authorization": "Bearer tok-alpha", "X-Tenant-Id": TENANT_A}
        store = app.state.store
        task_id = store.create_task(
            task_id="tsk_manretry01",
            tenant_id=TENANT_A,
            file_path=str(input_dir / "d.pdf"),
            file_name="d.pdf",
            file_type="pdf",
            params={},
            callback_url=None,
        ).task_id
        # simulate a gateway-outage suspension: valid chain queued -> ... -> suspended
        store.transition(task_id, states.RENDERING)
        store.transition(task_id, states.SLICING)
        store.transition(task_id, states.OCR)
        store.transition(task_id, states.SUSPENDED)
        resp = client.post(f"/v1/tasks/{task_id}/retry", headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == states.QUEUED
        final = wait_done(client, task_id, headers)
        assert final["status"] == states.DONE


def test_mem_limit_clamps_concurrency():
    from fusion_drawing_parser.config import OcrConfig, RenderConfig, SliceConfig, WorkerConfig
    from fusion_drawing_parser.worker.pool import WorkerPool

    class _Cfg:
        worker = WorkerConfig(concurrency=4)
        render = RenderConfig(max_pixels=16_000_000, mem_limit_gb=1.0)
        slice = SliceConfig()
        ocr = OcrConfig()
        task = None
        callback = None
        data_dir = "/var/empty/parser-unused"

    pool = WorkerPool(_Cfg(), _Cfg())
    # per-worker ~16M*9B=144MB; 1GB budget -> cap 6, but configured 4 -> min(4,6)=4
    assert pool.concurrency == 4

    class _TightCfg(_Cfg):
        render = RenderConfig(max_pixels=16_000_000, mem_limit_gb=0.3)

    tight = WorkerPool(_TightCfg(), _TightCfg())
    assert tight.concurrency == 2  # 0.3GB / 144MB -> cap 2 (clamped below configured 4)
