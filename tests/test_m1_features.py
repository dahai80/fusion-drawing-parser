import time

import pytest
from conftest import TENANT_A, TENANT_B, FakeIdentity, auth_headers
from fastapi.testclient import TestClient

from fusion_drawing_parser.api.app import build_app
from fusion_drawing_parser.config import AppConfig, ServerConfig
from fusion_drawing_parser.tasks import maintenance
from fusion_drawing_parser.tasks.store import TaskStore


def make_pdf_bytes(width=2000, height=1400) -> bytes:
    import fitz

    doc = fitz.open()
    page = doc.new_page(width=width, height=height)
    page.insert_text((72, 100), "beam KL-5 300x600", fontsize=18)
    data = doc.tobytes()
    doc.close()
    return data


def mount(app):
    fake_identity = FakeIdentity()
    fake_identity.bind("tok-alpha", TENANT_A)
    fake_identity.bind("tok-beta", TENANT_B)
    app.state.identity_client = fake_identity
    for mw in app.user_middleware:
        if getattr(mw.cls, "__name__", "") == "TenantMiddleware":
            mw.kwargs["verify_jwt"] = fake_identity.verify
            break
    app.middleware_stack = None
    app.build_middleware_stack()
    return fake_identity


def wait_done(client, task_id, headers, timeout_s=15.0):
    from fusion_drawing_parser.tasks import states

    deadline = time.time() + timeout_s
    body = {}
    while time.time() < deadline:
        body = client.get(f"/v1/tasks/{task_id}", headers=headers).json()
        if body["status"] in states.TERMINAL_STATES:
            return body
        time.sleep(0.05)
    raise TimeoutError(f"task {task_id} not terminal: {body.get('status')}")


@pytest.fixture()
def m1_client(tmp_path):
    cfg = AppConfig(
        server=ServerConfig(port=11491),
        data_dir=tmp_path / "data",
        allowed_input_dirs=[tmp_path / "inputs"],
    )
    app = build_app(cfg)
    mount(app)
    with TestClient(app) as tc:
        yield tc, cfg


def test_multipart_upload_end_to_end(m1_client):
    client, cfg = m1_client
    headers = auth_headers("tok-alpha", TENANT_A)
    resp = client.post(
        "/v1/parse",
        files={"file": ("drawing.pdf", make_pdf_bytes(), "application/pdf")},
        data={"callback_url": ""},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    task_id = resp.json()["task_id"]
    final = wait_done(client, task_id, headers)
    assert final["status"] == "done", final.get("errors")
    staged = list((cfg.data_dir / "uploads" / task_id).iterdir())
    assert len(staged) == 1 and staged[0].name == "drawing.pdf"


def test_multipart_rejects_bad_type(m1_client):
    client, _ = m1_client
    resp = client.post(
        "/v1/parse",
        files={"file": ("evil.exe", b"MZ", "application/octet-stream")},
        headers=auth_headers("tok-alpha", TENANT_A),
    )
    assert resp.status_code == 400
    assert resp.json()["error_code"] == "UNSUPPORTED_TYPE"


def test_json_parse_still_works(m1_client, tmp_path):
    client, _ = m1_client
    inputs = tmp_path / "inputs"
    inputs.mkdir(exist_ok=True)
    pdf = inputs / "a.pdf"
    pdf.write_bytes(make_pdf_bytes())
    resp = client.post("/v1/parse", json={"file_path": str(pdf)}, headers=auth_headers("tok-alpha", TENANT_A))
    assert resp.status_code == 200
    assert resp.json()["status"] == "queued"


def test_slice_download(m1_client):
    client, _ = m1_client
    headers = auth_headers("tok-alpha", TENANT_A)
    task_id = client.post(
        "/v1/parse",
        files={"file": ("drawing.pdf", make_pdf_bytes(), "application/pdf")},
        headers=headers,
    ).json()["task_id"]
    wait_done(client, task_id, headers)
    result = client.get(f"/v1/tasks/{task_id}/result", headers=headers).json()
    slice_id = result["slices"][0]["slice_id"]
    resp = client.get(f"/v1/tasks/{task_id}/slices/{slice_id}", headers=headers)
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    assert resp.headers["cache-control"] == "immutable"

    bad = client.get(f"/v1/tasks/{task_id}/slices/slc_9_9", headers=headers)
    assert bad.status_code == 404
    malformed = client.get(f"/v1/tasks/{task_id}/slices/slc_abc_$", headers=headers)
    assert malformed.status_code == 400

    other = client.get(f"/v1/tasks/{task_id}/slices/{slice_id}", headers=auth_headers("tok-beta", TENANT_B))
    assert other.status_code == 404


def test_ttl_purge_removes_expired(tmp_path):
    data_dir = tmp_path / "data"
    store = TaskStore(data_dir / "tasks.db")
    store.create_task("tsk_old", "t1", "/x/a.pdf", "a.pdf", "pdf", {}, None)
    for target in ("rendering", "slicing", "ocr", "assembling", "done"):
        store.transition("tsk_old", target)
    store._conn.execute("UPDATE tasks SET finished_at = ?", (time.time() - 30 * 86400,))
    store._conn.commit()
    store.create_task("tsk_fresh", "t1", "/x/b.pdf", "b.pdf", "pdf", {}, None)
    for target in ("rendering", "slicing", "ocr", "assembling", "done"):
        store.transition("tsk_fresh", target)

    work = data_dir / "work" / "tsk_old"
    work.mkdir(parents=True)
    result = data_dir / "results" / "tsk_old.json"
    result.parent.mkdir(parents=True, exist_ok=True)
    result.write_text("{}")

    purged = maintenance.purge_expired(store, data_dir, ttl_days=7)
    assert purged == 1
    assert store.get_task("tsk_old") is None
    assert store.get_task("tsk_fresh") is not None
    assert not work.exists()
    assert not result.exists()
    store.close()
