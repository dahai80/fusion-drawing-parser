from pathlib import Path

from fusion_drawing_parser.api import errors


def test_health_open(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["service"] == "fusion-drawing-parser"
    assert body["status"] == "ok"


def test_ready_open(client):
    resp = client.get("/ready")
    assert resp.status_code == 200


def test_metrics_open(client):
    resp = client.get("/metrics")
    assert resp.status_code == 200


def test_parse_requires_auth(client):
    resp = client.post("/v1/parse", json={"file_path": "/var/tmp/x.pdf"})  # noqa: S108
    assert resp.status_code == 401


def test_parse_rejects_path_outside_allowlist(client, tenant_a_headers):
    resp = client.post("/v1/parse", json={"file_path": "/etc/passwd"}, headers=tenant_a_headers)
    assert resp.status_code == 400
    assert resp.json()["error_code"] == errors.PATH_OUTSIDE_ALLOWLIST


def test_parse_rejects_unsupported_type(client, app_config, tenant_a_headers):
    bad = app_config.allowed_input_dirs[0] / "evil.exe"
    bad.write_bytes(b"mz")
    resp = client.post("/v1/parse", json={"file_path": str(bad)}, headers=tenant_a_headers)
    assert resp.status_code == 400
    assert resp.json()["error_code"] == errors.UNSUPPORTED_TYPE


def test_parse_creates_queued_task(client, app_config, tenant_a_headers):
    pdf = app_config.allowed_input_dirs[0] / "sample.pdf"
    resp = client.post("/v1/parse", json={"file_path": str(pdf)}, headers=tenant_a_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "queued"
    assert body["task_id"].startswith("tsk_")

    status = client.get(f"/v1/tasks/{body['task_id']}", headers=tenant_a_headers)
    assert status.status_code == 200
    assert status.json()["status"] == "queued"


def test_tenant_isolation_404(client, app_config, tenant_a_headers, tenant_b_headers):
    pdf = app_config.allowed_input_dirs[0] / "sample.pdf"
    resp = client.post("/v1/parse", json={"file_path": str(pdf)}, headers=tenant_a_headers)
    task_id = resp.json()["task_id"]

    cross = client.get(f"/v1/tasks/{task_id}", headers=tenant_b_headers)
    assert cross.status_code == 404
    assert cross.json()["error_code"] == errors.TASK_NOT_FOUND


def test_tenant_header_mismatch_rejected(client, tenant_a_headers):
    bad = dict(tenant_a_headers)
    bad["X-Tenant-Id"] = "other-tenant"
    resp = client.get("/v1/tasks", headers=bad)
    assert resp.status_code == 401


def test_revoked_token_rejected(client):
    client.identities.bind("tok-revoked", "tenant-alpha")
    client.identities.tokens["tok-revoked"]["revoked"] = True
    resp = client.get("/v1/tasks", headers={"Authorization": "Bearer tok-revoked", "X-Tenant-Id": "tenant-alpha"})
    assert resp.status_code == 401


def test_retry_invalid_state(client, app_config, tenant_a_headers):
    pdf = app_config.allowed_input_dirs[0] / "sample.pdf"
    task_id = client.post("/v1/parse", json={"file_path": str(pdf)}, headers=tenant_a_headers).json()["task_id"]
    resp = client.post(f"/v1/tasks/{task_id}/retry", headers=tenant_a_headers)
    assert resp.status_code == 409
    assert resp.json()["error_code"] == errors.INVALID_STATE


def test_delete_queued_cancels(client, app_config, tenant_a_headers):
    pdf = app_config.allowed_input_dirs[0] / "sample.pdf"
    task_id = client.post("/v1/parse", json={"file_path": str(pdf)}, headers=tenant_a_headers).json()["task_id"]
    resp = client.delete(f"/v1/tasks/{task_id}", headers=tenant_a_headers)
    assert resp.status_code == 200
    assert resp.json()["status"] == "cancelled"


def test_error_body_shape(client, tenant_a_headers):
    resp = client.get("/v1/tasks/tsk_nonexistent", headers=tenant_a_headers)
    assert resp.status_code == 404
    body = resp.json()
    assert set(body) >= {"error_code", "message", "request_id"}


def test_path_traversal_rejected(client, app_config, tenant_a_headers):
    sneaky = Path(app_config.allowed_input_dirs[0]) / ".." / ".." / "etc" / "passwd"
    resp = client.post("/v1/parse", json={"file_path": str(sneaky)}, headers=tenant_a_headers)
    assert resp.status_code == 400
    assert resp.json()["error_code"] == errors.PATH_OUTSIDE_ALLOWLIST
