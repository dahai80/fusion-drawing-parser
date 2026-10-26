import asyncio
import time
from pathlib import Path

import pytest
from conftest import TENANT_A, FakeIdentity, auth_headers
from fastapi.testclient import TestClient

from fusion_drawing_parser.api.app import build_app
from fusion_drawing_parser.api.routes_tasks import MAX_FILE_BYTES
from fusion_drawing_parser.clients import gateway as gateway_mod
from fusion_drawing_parser.config import AppConfig, ServerConfig
from fusion_drawing_parser.pipeline import detect_frame
from fusion_drawing_parser.tasks import states
from fusion_drawing_parser.worker.ocr import OcrClient

FIXTURES = Path(__file__).parent / "fixtures"


class SlowOcr(OcrClient):
    def __init__(self, delay_s: float = 0.3):
        self.delay_s = delay_s
        self.calls = 0
        self.stop = False

    async def recognize(self, slice_meta, params):
        self.calls += 1
        await asyncio.sleep(self.delay_s)
        return "some annotation text", 0.9, "annotation"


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


def _make_pdf(path, width=2000, height=1400):
    import fitz

    doc = fitz.open()
    page = doc.new_page(width=width, height=height)
    page.insert_text((72, 100), "beam KL-5 300x600", fontsize=18)
    doc.save(path)
    doc.close()


def _build(tmp_path, ocr=None, run_worker=True):
    input_dir = tmp_path / "inputs"
    input_dir.mkdir(exist_ok=True)
    _make_pdf(input_dir / "drawing.pdf")
    cfg = AppConfig(
        server=ServerConfig(port=11491),
        data_dir=tmp_path / "data",
        allowed_input_dirs=[input_dir],
    )
    app = build_app(cfg, ocr=ocr, run_worker=run_worker)
    _mount(app)
    return app, cfg


def _wait_status(client, task_id, headers, predicate, timeout_s=15.0):
    deadline = time.time() + timeout_s
    body = {}
    while time.time() < deadline:
        body = client.get(f"/v1/tasks/{task_id}", headers=headers).json()
        if predicate(body["status"]):
            return body
        time.sleep(0.05)
    raise TimeoutError(f"task {task_id} never reached target status: {body.get('status')}")


def test_file_size_limit_rejects_oversize(tmp_path):
    app, cfg = _build(tmp_path)
    big = cfg.allowed_input_dirs[0] / "big.pdf"
    with open(big, "wb") as fh:
        fh.write(b"%PDF-1.4 stub")
        fh.truncate(MAX_FILE_BYTES + 1)
    with TestClient(app) as client:
        headers = auth_headers("tok-alpha", TENANT_A)
        resp = client.post("/v1/parse", json={"file_path": str(big)}, headers=headers)
        assert resp.status_code == 400
        assert "too large" in resp.json()["message"]


def test_slice_dir_layout_matches_prd(tmp_path):
    ocr = SlowOcr(delay_s=0.0)
    app, cfg = _build(tmp_path, ocr=ocr)
    with TestClient(app) as client:
        headers = auth_headers("tok-alpha", TENANT_A)
        pdf = cfg.allowed_input_dirs[0] / "drawing.pdf"
        task_id = client.post("/v1/parse", json={"file_path": str(pdf)}, headers=headers).json()["task_id"]
        final = _wait_status(client, task_id, headers, lambda s: s == states.DONE)
        assert final["status"] == "done"
        # PRD M2-4: slice images live under {DATA_DIR}/slices/{task_id}/
        slice_dir = cfg.data_dir / "slices" / task_id
        assert slice_dir.is_dir()
        assert list(slice_dir.glob("p0_s*.png"))
        # slice-serving API resolves from the same layout
        result = client.get(f"/v1/tasks/{task_id}/result", headers=headers).json()
        slice_id = result["slices"][0]["slice_id"]
        resp = client.get(f"/v1/tasks/{task_id}/slices/{slice_id}", headers=headers)
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "immutable"
        # PRD M3-2: prompt template version recorded for provenance
        assert result["params"]["prompt_version"] == gateway_mod.PROMPT_VERSION


def test_cancel_running_task_stops_worker(tmp_path):
    ocr = SlowOcr(delay_s=0.3)
    app, cfg = _build(tmp_path, ocr=ocr)
    with TestClient(app) as client:
        headers = auth_headers("tok-alpha", TENANT_A)
        pdf = cfg.allowed_input_dirs[0] / "drawing.pdf"
        task_id = client.post("/v1/parse", json={"file_path": str(pdf)}, headers=headers).json()["task_id"]
        _wait_status(client, task_id, headers, lambda s: s == states.OCR)
        resp = client.delete(f"/v1/tasks/{task_id}", headers=headers)
        assert resp.status_code == 200
        assert resp.json()["status"] == states.CANCELLED
        # worker must stop consuming slices after the cancel checkpoint
        calls_at_cancel = ocr.calls
        time.sleep(1.0)
        assert ocr.calls <= calls_at_cancel + 2
        body = client.get(f"/v1/tasks/{task_id}", headers=headers).json()
        assert body["status"] == states.CANCELLED


@pytest.mark.asyncio
async def test_transient_failures_retry_three_times_then_raise(monkeypatch):
    from fusion_drawing_parser.clients.gateway import GatewayOcrClient, GatewayOcrError

    class Resp:
        status_code = 500
        text = "boom"

    class FailingClient:
        def __init__(self):
            self.calls = 0

        async def post(self, *a, **kw):
            self.calls += 1
            return Resp()

    async def _no_backoff(attempt):
        return None

    monkeypatch.setattr(gateway_mod, "_backoff", _no_backoff)
    client = GatewayOcrClient.__new__(GatewayOcrClient)
    client.base_url = "http://127.0.0.1:19999"
    client.api_key = None
    client.deadline_s = 300
    client._client = FailingClient()
    with pytest.raises(GatewayOcrError):
        await client._chat({"model": "m"})
    # initial attempt + MAX_TRANSIENT_RETRIES retries
    assert client._client.calls == 1 + gateway_mod.MAX_TRANSIENT_RETRIES


def test_packaged_prompts_loaded_with_version():
    from fusion_drawing_parser.clients.gateway import _PACKAGED_PROMPTS, PROMPT_VERSION

    assert PROMPT_VERSION >= 1
    for name in ("drawing_ocr.txt", "drawing_table.txt", "drawing_title_bar.txt"):
        assert (_PACKAGED_PROMPTS / name).exists(), f"packaged prompt missing: {name}"


def test_fixture_standard_frame_detected():
    info = detect_frame(FIXTURES / "standard_frame.png")
    assert info.get("frame_bbox") is not None
    assert info.get("title_bar_bbox") is not None


def test_fixture_handdrawn_degrades_to_grid():
    info = detect_frame(FIXTURES / "handdrawn_degraded.png")
    # wobbly strokes: no standard frame -> pipeline must fall back to grid slicing
    assert info.get("frame_bbox") is None


def test_health_reports_worker_and_gateway(tmp_path):
    app, _ = _build(tmp_path, ocr=SlowOcr(delay_s=0.0))
    with TestClient(app) as client:
        resp = client.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["version"]
        assert body["worker"]["concurrency"] >= 1
        assert "reachable" in body["gateway"]
        assert "model" in body["gateway"]


class RecordingOcr(OcrClient):
    def __init__(self):
        self.seen_params: list[dict] = []

    async def recognize(self, slice_meta, params):
        self.seen_params.append(dict(params))
        return "annot", 0.99, "annotation"

    async def recognize_table(self, slice_meta, params):
        return None, 0.0

    async def recognize_title_bar(self, slice_meta, params):
        return None, 0.0

    async def self_check(self, slices, text_chunks, ocr, params, qa_cfg, conf_threshold):
        return None


def test_unknown_param_rejected_400(tmp_path):
    app, cfg = _build(tmp_path, ocr=SlowOcr(delay_s=0.0))
    with TestClient(app) as client:
        headers = auth_headers("tok-alpha", TENANT_A)
        pdf = str(cfg.allowed_input_dirs[0] / "drawing.pdf")
        resp = client.post("/v1/parse", json={"file_path": pdf, "params": {"bogus": 1}}, headers=headers)
        assert resp.status_code == 400
        assert "unknown params" in resp.json()["message"]
        # bool is not an int for dpi even though isinstance(True, int)
        resp = client.post("/v1/parse", json={"file_path": pdf, "params": {"dpi": True}}, headers=headers)
        assert resp.status_code == 400
        # batch endpoint validates params too
        resp = client.post("/v1/parse/batch", json={"file_paths": [pdf], "params": {"nope": 1}}, headers=headers)
        assert resp.status_code == 400


def test_per_request_params_override_config(tmp_path):
    ocr = RecordingOcr()
    app, cfg = _build(tmp_path, ocr=ocr)
    with TestClient(app) as client:
        headers = auth_headers("tok-alpha", TENANT_A)
        pdf = str(cfg.allowed_input_dirs[0] / "drawing.pdf")
        resp = client.post(
            "/v1/parse",
            json={
                "file_path": pdf,
                "params": {"dpi": 100, "slice_px": 1024, "model": "test-vlm", "conf_threshold": 0.5},
            },
            headers=headers,
        )
        assert resp.status_code == 200
        task_id = resp.json()["task_id"]
        _wait_status(client, task_id, headers, lambda s: s == states.DONE)
        result = client.get(f"/v1/tasks/{task_id}/result", headers=headers).json()
        # merged params recorded in the result (PRD §7)
        assert result["params"]["dpi"] == 100
        assert result["params"]["slice_px"] == 1024
        assert result["params"]["model"] == "test-vlm"
        assert result["params"]["conf_threshold"] == 0.5
        # OCR client saw the per-request model, not the config default
        assert ocr.seen_params and all(p["model"] == "test-vlm" for p in ocr.seen_params)
        # PRD §8.4: per-stage duration stats
        stage_ms = result["stats"]["stage_ms"]
        assert set(stage_ms) >= {"render", "slice", "ocr", "assemble"}


def test_retry_redispatches_idle_pool(tmp_path, monkeypatch):
    ocr = SlowOcr(delay_s=0.0)
    app, cfg = _build(tmp_path, ocr=ocr)
    pdf = str(cfg.allowed_input_dirs[0] / "drawing.pdf")
    real_render = None

    from fusion_drawing_parser import pipeline as pipeline_mod

    real_render = pipeline_mod.render_pages

    def flaky_render(*args, **kwargs):
        if flaky_render.calls == 0:
            flaky_render.calls += 1
            raise RuntimeError("render exploded on first attempt")
        flaky_render.calls += 1
        return real_render(*args, **kwargs)

    flaky_render.calls = 0
    monkeypatch.setattr(pipeline_mod, "render_pages", flaky_render)
    with TestClient(app) as client:
        headers = auth_headers("tok-alpha", TENANT_A)
        task_id = client.post("/v1/parse", json={"file_path": pdf}, headers=headers).json()["task_id"]
        _wait_status(client, task_id, headers, lambda s: s == states.FAILED)
        # regression: retry used to leave the task QUEUED forever on an idle pool
        resp = client.post(f"/v1/tasks/{task_id}/retry", headers=headers)
        assert resp.status_code == 200
        final = _wait_status(client, task_id, headers, lambda s: s == states.DONE)
        assert final["status"] == states.DONE


def test_list_total_counts_beyond_limit(tmp_path):
    app, cfg = _build(tmp_path, ocr=SlowOcr(delay_s=0.0))
    with TestClient(app) as client:
        headers = auth_headers("tok-alpha", TENANT_A)
        pdf = str(cfg.allowed_input_dirs[0] / "drawing.pdf")
        for _ in range(3):
            assert client.post("/v1/parse", json={"file_path": pdf}, headers=headers).status_code == 200
        body = client.get("/v1/tasks", params={"limit": 2}, headers=headers).json()
        assert len(body["tasks"]) == 2
        assert body["total"] >= 3
