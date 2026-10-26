import time

import pytest
from conftest import TENANT_A, FakeIdentity, auth_headers
from fastapi.testclient import TestClient

from fusion_drawing_parser.adapters.fusion_rag import to_fusion_rag_ingest
from fusion_drawing_parser.api.app import build_app
from fusion_drawing_parser.config import AppConfig, ServerConfig
from fusion_drawing_parser.worker.ocr import OcrClient


class LowConfOcr(OcrClient):
    async def recognize(self, slice_meta, params):
        return "blurry text", 0.3, "annotation"


def wait_done(client, task_id, headers, timeout_s=15.0):
    deadline = time.time() + timeout_s
    body = {}
    while time.time() < deadline:
        body = client.get(f"/v1/tasks/{task_id}", headers=headers).json()
        if body["status"] in ("done", "failed"):
            return body
        time.sleep(0.05)
    raise TimeoutError(f"task not terminal: {body.get('status')}")


@pytest.fixture()
def done_task(tmp_path):
    """Run a tiny task end-to-end with all-low-confidence OCR; return (client, task_id, cfg)."""
    import fitz

    inputs = tmp_path / "inputs"
    inputs.mkdir()
    doc = fitz.open()
    page = doc.new_page(width=600, height=400)
    page.insert_text((50, 50), "blurry", fontsize=12)
    pdf = inputs / "d.pdf"
    pdf.write_bytes(doc.tobytes())
    doc.close()

    cfg = AppConfig(server=ServerConfig(port=11491), data_dir=tmp_path / "data", allowed_input_dirs=[inputs])
    app = build_app(cfg, ocr=LowConfOcr())
    fi = FakeIdentity()
    fi.bind("tok-alpha", TENANT_A)
    app.state.identity_client = fi
    for mw in app.user_middleware:
        if getattr(mw.cls, "__name__", "") == "TenantMiddleware":
            mw.kwargs["verify_jwt"] = fi.verify
            break
    app.middleware_stack = None
    app.build_middleware_stack()
    headers = auth_headers("tok-alpha", TENANT_A)
    with TestClient(app) as client:
        task_id = client.post("/v1/parse", json={"file_path": str(pdf)}, headers=headers).json()["task_id"]
        final = wait_done(client, task_id, headers)
        assert final["status"] == "done", final.get("errors")
        yield client, task_id, cfg, headers


def test_review_csv_export(done_task):
    client, task_id, _cfg, headers = done_task
    resp = client.get(f"/v1/tasks/{task_id}/review.csv", headers=headers)
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/csv")
    lines = resp.text.strip().splitlines()
    assert lines[0].startswith("task_id,chunk_id,page,bbox,slice_id,ocr_confidence,kind,text")
    assert len(lines) >= 2  # header + at least one low-confidence chunk
    assert "0.3" in lines[1]
    assert "blurry text" in lines[1]


def test_review_csv_conflict_when_not_done(tmp_path):
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    pdf = inputs / "d.pdf"
    pdf.write_bytes(b"%PDF-1.4 stub")
    cfg = AppConfig(server=ServerConfig(port=11491), data_dir=tmp_path / "data", allowed_input_dirs=[inputs])
    app = build_app(cfg, run_worker=False)
    fi = FakeIdentity()
    fi.bind("tok-alpha", TENANT_A)
    app.state.identity_client = fi
    for mw in app.user_middleware:
        if getattr(mw.cls, "__name__", "") == "TenantMiddleware":
            mw.kwargs["verify_jwt"] = fi.verify
            break
    app.middleware_stack = None
    app.build_middleware_stack()
    with TestClient(app) as client:
        headers = auth_headers("tok-alpha", TENANT_A)
        task_id = client.post("/v1/parse", json={"file_path": str(pdf)}, headers=headers).json()["task_id"]
        resp = client.get(f"/v1/tasks/{task_id}/review.csv", headers=headers)
        assert resp.status_code == 409


def test_fusion_rag_adapter_shape():
    result = {
        "schema_version": 1,
        "task_id": "tsk_x",
        "params": {"conf_threshold": 0.6},
        "source": {"file_name": "S-102.pdf", "sha256": "abc"},
        "text_chunks": [
            {
                "chunk_id": "chk_1",
                "text": "beam KL-5",
                "page": 3,
                "bbox": [1, 2, 3, 4],
                "slice_id": "slc_3_0",
                "ocr_confidence": 0.42,
                "low_confidence": True,
                "kind": "dimension",
            },
            {
                "chunk_id": "chk_2",
                "text": "",
                "page": 4,
                "bbox": [],
                "slice_id": None,
                "ocr_confidence": 1.0,
                "low_confidence": False,
                "kind": "annotation",
            },
        ],
        "tables": [
            {
                "table_id": "tbl_1",
                "page": 3,
                "bbox": [0, 0, 10, 10],
                "table_json": {"header": ["member", "section"], "rows": [["KL-5", "300x600"], ["KL-6", None]]},
                "ocr_confidence": 0.9,
            }
        ],
    }
    payload = to_fusion_rag_ingest(result, kb_id="kb-1", base_url="http://127.0.0.1:11491")
    assert payload["kb_id"] == "kb-1"
    assert payload["source"] == {
        "file_name": "S-102.pdf",
        "sha256": "abc",
        "parser": "fusion-drawing-parser",
        "schema_version": 1,
    }
    docs = payload["documents"]
    # empty-text chunk skipped; table linearization adds one doc
    assert len(docs) == 2
    doc = docs[0]
    assert doc["text"] == "beam KL-5"
    md = doc["metadata"]
    assert md["page_no"] == 3
    assert md["ocr_confidence"] == 0.42
    assert md["low_confidence"] is True
    assert md["slice_ref"]["url"] == "http://127.0.0.1:11491/v1/tasks/tsk_x/slices/slc_3_0"
    table_doc = docs[1]
    assert table_doc["metadata"]["kind"] == "table"
    assert "KL-5 | 300x600" in table_doc["text"]
    assert "null" in table_doc["text"]  # None cell linearized explicitly
    assert table_doc["metadata"]["low_confidence"] is False


def test_metrics_endpoint(done_task):
    client, _, _, _ = done_task
    resp = client.get("/metrics")
    assert resp.status_code == 200
    assert "parser" in resp.text or "#" in resp.text  # prometheus exposition


def test_parse_batch_endpoint(tmp_path):
    import fitz

    from fusion_drawing_parser.api.app import build_app

    inputs = tmp_path / "inputs"
    inputs.mkdir()
    for i in range(3):
        doc = fitz.open()
        page = doc.new_page(width=800, height=600)
        page.insert_text((50, 50), f"sheet {i}", fontsize=12)
        (inputs / f"d{i}.pdf").write_bytes(doc.tobytes())
        doc.close()

    cfg = AppConfig(server=ServerConfig(port=11491), data_dir=tmp_path / "data", allowed_input_dirs=[inputs])
    app = build_app(cfg, run_worker=False)
    fi = FakeIdentity()
    fi.bind("tok-alpha", TENANT_A)
    app.state.identity_client = fi
    for mw in app.user_middleware:
        if getattr(mw.cls, "__name__", "") == "TenantMiddleware":
            mw.kwargs["verify_jwt"] = fi.verify
            break
    app.middleware_stack = None
    app.build_middleware_stack()
    with TestClient(app) as client:
        headers = auth_headers("tok-alpha", TENANT_A)
        paths = [str(inputs / f"d{i}.pdf") for i in range(3)] + ["/etc/hosts"]
        resp = client.post("/v1/parse/batch", json={"file_paths": paths}, headers=headers)
        assert resp.status_code == 200
        body = resp.json()
        assert body["accepted"] == 3
        assert len(body["results"]) == 4
        rejected = [r for r in body["results"] if "error_code" in r]
        assert rejected and rejected[0]["error_code"] == "PATH_OUTSIDE_ALLOWLIST"
        # >100 rejected wholesale
        big = client.post("/v1/parse/batch", json={"file_paths": paths * 40}, headers=headers)
        assert big.status_code == 400
        assert "100" in big.json()["message"]
