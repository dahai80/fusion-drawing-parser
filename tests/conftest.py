import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fusion_drawing_parser.api.app import build_app
from fusion_drawing_parser.config import AppConfig, ServerConfig
from fusion_drawing_parser.tasks import ids

TENANT_A = "tenant-alpha"
TENANT_B = "tenant-beta"


class FakeIdentity:
    def __init__(self):
        self.tokens: dict[str, dict] = {}

    def bind(self, token: str, tid: str) -> None:
        self.tokens[token] = {"tid": tid, "role": "admin", "revoked": False, "tenant_status": "active"}

    async def verify(self, token: str) -> dict | None:
        claims = self.tokens.get(token)
        if claims is None:
            return None
        if claims.get("revoked"):
            return None
        if claims.get("tenant_status") not in (None, "", "active"):
            return None
        return claims


@pytest.fixture()
def app_config(tmp_path: Path) -> AppConfig:
    input_dir = tmp_path / "inputs"
    input_dir.mkdir()
    (input_dir / "sample.pdf").write_bytes(b"%PDF-1.4 stub")
    cfg = AppConfig(
        server=ServerConfig(port=11491),
        data_dir=tmp_path / "data",
        allowed_input_dirs=[input_dir],
    )
    return cfg


@pytest.fixture()
def client(app_config: AppConfig):
    app = build_app(app_config, run_worker=False)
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
    with TestClient(app) as tc:
        tc.identities = fake_identity  # type: ignore[attr-defined]
        yield tc


def auth_headers(token: str, tenant: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Tenant-Id": tenant}


@pytest.fixture()
def tenant_a_headers():
    return auth_headers("tok-alpha", TENANT_A)


@pytest.fixture()
def tenant_b_headers():
    return auth_headers("tok-beta", TENANT_B)


@pytest.fixture()
def make_task_id():
    def _make() -> str:
        return ids.new_id("tsk")

    return _make


@pytest.fixture(scope="session")
def event_loop():
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()
