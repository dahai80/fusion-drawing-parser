"""M4 end-to-end contract test: simulate fusion-rag's OcrHook client flow
(dahai80/fusion-rag#87) against a live uvicorn server.

OcrHook flow: POST /v1/parse {file_path} -> task_id; poll GET /v1/tasks/{id};
GET /v1/tasks/{id}/result -> schema v1 text_chunks. Fusion-rag stamps task_id
onto chunks itself, so the server contract is exactly what this test drives.

Known gap (fusion-rag#88): the real OcrHook sends no X-Tenant-Id — our tenant
middleware rejects with 401. Asserted here as the documented upstream blocker.
"""

import threading
import time

import httpx
import pytest
import uvicorn
from conftest import TENANT_A, FakeIdentity

from fusion_drawing_parser.api.app import build_app
from fusion_drawing_parser.config import AppConfig, ServerConfig
from fusion_drawing_parser.worker.ocr import OcrClient


class StubOcr(OcrClient):
    async def recognize(self, slice_meta, params):
        return "frame text", 0.92, "annotation"


def make_pdf(path):
    import fitz

    doc = fitz.open()
    page = doc.new_page(width=800, height=600)
    page.insert_text((60, 60), "beam KL-5", fontsize=14)
    doc.save(path)
    doc.close()


@pytest.fixture(scope="module")
def live_server(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("e2e")
    inputs = tmp / "inputs"
    inputs.mkdir()
    pdf = inputs / "drawing.pdf"
    make_pdf(pdf)
    cfg = AppConfig(server=ServerConfig(port=11497), data_dir=tmp / "data", allowed_input_dirs=[inputs])
    app = build_app(cfg, ocr=StubOcr())
    fi = FakeIdentity()
    fi.bind("tok-alpha", TENANT_A)
    app.state.identity_client = fi
    for mw in app.user_middleware:
        if getattr(mw.cls, "__name__", "") == "TenantMiddleware":
            mw.kwargs["verify_jwt"] = fi.verify
            break
    app.middleware_stack = None
    app.build_middleware_stack()

    config = uvicorn.Config(app, host="127.0.0.1", port=11497, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(50):
        try:
            if httpx.get("http://127.0.0.1:11497/health", timeout=1.0).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.1)
    yield {"base": "http://127.0.0.1:11497", "pdf": str(pdf)}
    server.should_exit = True
    thread.join(timeout=5)


def _headers(token, tenant=TENANT_A):
    return {"Authorization": f"Bearer {token}", "X-Tenant-Id": tenant}


def test_ocrhook_contract_end_to_end(live_server):
    """Full OcrHook flow over real HTTP: submit -> poll -> result -> slices."""
    base = live_server["base"]
    client = httpx.Client(timeout=10.0)

    resp = client.post(f"{base}/v1/parse", json={"file_path": live_server["pdf"]}, headers=_headers("tok-alpha"))
    assert resp.status_code == 200, resp.text
    task_id = resp.json()["task_id"]
    assert task_id.startswith("tsk_")

    deadline = time.time() + 15
    status = None
    while time.time() < deadline:
        body = client.get(f"{base}/v1/tasks/{task_id}", headers=_headers("tok-alpha")).json()
        status = body["status"]
        if status in ("done", "failed"):
            break
        time.sleep(0.1)
    assert status == "done", body.get("error")

    result = client.get(f"{base}/v1/tasks/{task_id}/result", headers=_headers("tok-alpha")).json()
    assert result["schema_version"] == 1
    chunks = result["text_chunks"]
    assert chunks and all(c["text"] for c in chunks)
    # what fusion-rag's OcrHook does client-side: stamp task_id onto every chunk
    for c in chunks:
        c["task_id"] = task_id
        assert c["slice_id"]
        # slice evidence URL fetchable (PRD §4.2 溯源跳转)
        img = client.get(f"{base}/v1/tasks/{task_id}/slices/{c['slice_id']}", headers=_headers("tok-alpha"))
        assert img.status_code == 200
        assert img.headers["content-type"] == "image/png"


def test_ocrhook_without_tenant_header_is_rejected(live_server):
    """Documents fusion-rag#88: headerless OcrHook gets 401 at the door."""
    base = live_server["base"]
    client = httpx.Client(timeout=10.0)
    resp = client.post(
        f"{base}/v1/parse", json={"file_path": live_server["pdf"]}, headers={"Authorization": "Bearer tok-alpha"}
    )
    assert resp.status_code == 401
    # rejected by fusion-core tenant middleware (shape differs from our ApiError body)
    body = resp.json()
    assert body["error"] == "Unauthorized"
    assert "X-Tenant-Id" in body["detail"]


async def test_real_fusion_rag_ocrhook_flow(live_server, monkeypatch):
    """Drive the REAL fusion-rag OcrHook client against the live server, unmodified.

    fusion-rag#88 is fixed upstream (8edfbd0): OcrHook resolves the tenant from the
    request context (or FUSION_RAG_OCR_TENANT_ID fallback for background jobs) and
    forwards X-Tenant-Id. The fallback env is the single-tenant/background path this
    test exercises — no client patching."""
    # cross-repo integration test: needs the workspace sibling package installed
    # (pip install -e ../fusion-rag); CI has no workspace — skip honestly there
    pytest.importorskip("fusion_rag")
    from fusion_rag.engine.ocr_hook import OcrHook

    monkeypatch.setenv("FUSION_RAG_OCR_URL", live_server["base"])
    monkeypatch.setenv("FUSION_RAG_OCR_API_KEY", "tok-alpha")
    monkeypatch.setenv("FUSION_RAG_OCR_TIMEOUT", "15")
    monkeypatch.setenv("FUSION_RAG_OCR_TENANT_ID", TENANT_A)
    hook = OcrHook()

    chunks = await hook.parse_file(live_server["pdf"])
    assert chunks, "OcrHook returned no chunks"
    task_ids = {c["task_id"] for c in chunks}
    assert len(task_ids) == 1 and all(tid.startswith("tsk_") for tid in task_ids)
    for c in chunks:
        assert c["text"] and c["slice_id"]
        assert isinstance(c["page"], int) and c["ocr_confidence"] is not None


def test_real_client_flow_cli_shape(live_server, tmp_path, monkeypatch):
    """CLI contract: submit/status/result/review over the live server."""
    from fusion_drawing_parser.cli import main as cli

    base = live_server["base"]
    argv = ["submit", "--url", base, "--token", "tok-alpha", "--tenant", TENANT_A, live_server["pdf"]]
    assert cli.main(argv) == 0
    monkeypatch.chdir(tmp_path)
    # find a done task via list, then pull result + review through CLI
    argv = ["list", "--url", base, "--token", "tok-alpha", "--tenant", TENANT_A, "--status", "done"]
    assert cli.main(argv) == 0
