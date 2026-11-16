import time

import pytest
from conftest import TENANT_A, FakeIdentity, auth_headers
from fastapi.testclient import TestClient

from fusion_drawing_parser.api.app import build_app
from fusion_drawing_parser.config import AppConfig, ServerConfig, WorkerConfig
from fusion_drawing_parser.tasks import states
from fusion_drawing_parser.tasks.store import TaskStore
from fusion_drawing_parser.worker.ocr import OcrClient


class FakeOcr(OcrClient):
    def __init__(self, confidence: float = 0.9):
        self.confidence = confidence
        self.calls = 0

    async def recognize(self, slice_meta, params):
        self.calls += 1
        return f"slice p{slice_meta['page']} bbox={slice_meta['bbox']} annotation", self.confidence, "annotation"


def make_pdf(path, width=2000, height=1400):
    import fitz

    doc = fitz.open()
    page = doc.new_page(width=width, height=height)
    page.insert_text((72, 100), "beam KL-5 300x600", fontsize=18)
    page.insert_text((72, 140), "stirrup 8@100/200(2)", fontsize=14)
    doc.save(path)
    doc.close()


def _mount(app):
    fake_identity = FakeIdentity()
    fake_identity.bind("tok-alpha", TENANT_A)
    app.state.identity_client = fake_identity
    for mw in app.user_middleware:
        if getattr(mw.cls, "__name__", "") == "TenantMiddleware":
            mw.kwargs["verify_jwt"] = fake_identity.verify
            break
    app.middleware_stack = None
    app.build_middleware_stack()
    return fake_identity


def wait_done(client, task_id, headers, timeout_s=60.0):
    deadline = time.time() + timeout_s
    body = {}
    while time.time() < deadline:
        body = client.get(f"/v1/tasks/{task_id}", headers=headers).json()
        if body["status"] in states.TERMINAL_STATES:
            return body
        time.sleep(0.05)
    raise TimeoutError(f"task {task_id} not terminal within {timeout_s}s: {body.get('status')}")


@pytest.fixture()
def worker_client(tmp_path):
    input_dir = tmp_path / "inputs"
    input_dir.mkdir()
    make_pdf(input_dir / "drawing.pdf")
    cfg = AppConfig(
        server=ServerConfig(port=11491),
        data_dir=tmp_path / "data",
        allowed_input_dirs=[input_dir],
        worker=WorkerConfig(concurrency=2),
    )
    app = build_app(cfg, ocr=FakeOcr(confidence=0.9))
    _mount(app)
    with TestClient(app) as tc:
        yield tc, cfg, auth_headers("tok-alpha", TENANT_A)


def test_pdf_end_to_end(worker_client):
    client, cfg, headers = worker_client
    pdf = cfg.allowed_input_dirs[0] / "drawing.pdf"
    body = client.post("/v1/parse", json={"file_path": str(pdf)}, headers=headers).json()
    final = wait_done(client, body["task_id"], headers)
    assert final["status"] == "done", final.get("errors")

    result = client.get(f"/v1/tasks/{body['task_id']}/result", headers=headers)
    assert result.status_code == 200
    data = result.json()
    assert data["schema_version"] == 1
    assert data["source"]["pages"] == 1
    assert data["source"]["sha256"]
    assert data["stats"]["slices_total"] >= 2
    assert len(data["text_chunks"]) == data["stats"]["slices_total"]
    chunk = data["text_chunks"][0]
    assert chunk["page"] == 0
    # cross-validation (PRD §M3-3): the fake OCR embeds bbox in its text, so
    # overlapping slices "disagree" — one mismatch penalty per chunk (0.9 - 0.1)
    assert chunk["ocr_confidence"] == pytest.approx(0.8)
    assert chunk["low_confidence"] is False
    assert all(s["slice_path"] for s in data["slices"])


def test_low_confidence_flagged(worker_client):
    client, cfg, headers = worker_client
    client.app.state.worker.ocr = FakeOcr(confidence=0.3)
    pdf = cfg.allowed_input_dirs[0] / "drawing.pdf"
    task_id = client.post("/v1/parse", json={"file_path": str(pdf)}, headers=headers).json()["task_id"]
    final = wait_done(client, task_id, headers)
    assert final["status"] == "done"
    data = client.get(f"/v1/tasks/{task_id}/result", headers=headers).json()
    assert data["stats"]["low_confidence"] == data["stats"]["slices_total"]
    assert all(c["low_confidence"] for c in data["text_chunks"])


def test_result_conflict_when_not_done(app_config):
    real_pdf = app_config.allowed_input_dirs[0] / "real.pdf"
    make_pdf(real_pdf, width=800, height=600)
    app = build_app(app_config, run_worker=False)
    _mount(app)
    with TestClient(app) as client:
        headers = auth_headers("tok-alpha", TENANT_A)
        task_id = client.post("/v1/parse", json={"file_path": str(real_pdf)}, headers=headers).json()["task_id"]
        resp = client.get(f"/v1/tasks/{task_id}/result", headers=headers)
        assert resp.status_code == 409
        assert resp.json()["error_code"] == "INVALID_STATE"


def test_recovery_after_restart(tmp_path):
    input_dir = tmp_path / "inputs"
    input_dir.mkdir()
    make_pdf(input_dir / "drawing.pdf", width=800, height=600)
    cfg = AppConfig(server=ServerConfig(port=11491), data_dir=tmp_path / "data", allowed_input_dirs=[input_dir])
    headers = auth_headers("tok-alpha", TENANT_A)

    from fusion_drawing_parser.tasks import ids

    store = TaskStore(cfg.data_dir / "tasks.db")
    task_id = ids.new_id("tsk")
    store.create_task(
        task_id=task_id,
        tenant_id=TENANT_A,
        file_path=str(input_dir / "drawing.pdf"),
        file_name="drawing.pdf",
        file_type="pdf",
        params={},
        callback_url=None,
    )
    store.transition(task_id, states.RENDERING)  # simulate crash mid-pipeline
    store.close()

    app = build_app(cfg, ocr=FakeOcr())
    _mount(app)
    with TestClient(app) as client:
        final = wait_done(client, task_id, headers)
        assert final["status"] == "done", final.get("errors")
