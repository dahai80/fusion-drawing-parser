import asyncio

import httpx
import pytest

from fusion_drawing_parser.clients import gateway as gateway_module
from fusion_drawing_parser.clients.callback import CallbackSender, sign_body, stats_from_result
from fusion_drawing_parser.clients.gateway import GatewayOcrClient, GatewayOcrError
from fusion_drawing_parser.config import AppConfig, CallbackConfig, GatewayConfig, OcrConfig


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    async def _instant(_attempt):
        return None

    monkeypatch.setattr(gateway_module, "_backoff", _instant)


def make_ocr(handler, model="Qwen2.5-VL-7B-Instruct-4bit", deadline=1.0) -> GatewayOcrClient:
    cfg = AppConfig(
        gateway=GatewayConfig(base_url="http://127.0.0.1:11432"),
        ocr=OcrConfig(model=model, cold_start_deadline_s=deadline),
        api_key="test-key",
    )
    client = GatewayOcrClient(cfg)
    client._client = httpx.AsyncClient(base_url="http://127.0.0.1:11432", transport=httpx.MockTransport(handler))
    return client


async def test_recognize_parses_gateway_json(tmp_path):
    png = tmp_path / "s.png"
    png.write_bytes(b"\x89PNG stub")

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.read()
        assert b"data:image/png;base64" in body
        assert request.headers["Authorization"] == "Bearer test-key"
        content = '{"text": "beam KL-5 300x600", "confidence": 0.93, "kind": "dimension"}'
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    ocr = make_ocr(handler)
    text, conf, kind = await ocr.recognize({"page": 0, "bbox": [0, 0, 10, 10], "slice_path": str(png)}, {})
    assert text == "beam KL-5 300x600"
    assert conf == 0.93
    assert kind == "dimension"


async def test_recognize_retries_on_502_cold_start(tmp_path):
    png = tmp_path / "s.png"
    png.write_bytes(b"\x89PNG stub")
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(502, text="model loading")
        content = '{"text": "ok", "confidence": 0.8, "kind": "note"}'
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    ocr = make_ocr(handler)
    text, conf, _ = await ocr.recognize({"page": 0, "bbox": [0, 0, 10, 10], "slice_path": str(png)}, {})
    assert text == "ok"
    assert conf == 0.8
    assert calls["n"] == 3


async def test_recognize_502_past_deadline_raises(tmp_path):
    png = tmp_path / "s.png"
    png.write_bytes(b"\x89PNG stub")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="model loading")

    ocr = make_ocr(handler, deadline=0.01)
    with pytest.raises(GatewayOcrError, match="cold-start deadline"):
        await ocr.recognize({"page": 0, "bbox": [0, 0, 10, 10], "slice_path": str(png)}, {})


async def test_recognize_raw_prose_falls_back_low_confidence(tmp_path):
    png = tmp_path / "s.png"
    png.write_bytes(b"\x89PNG stub")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "some dimension text"}}]})

    ocr = make_ocr(handler)
    text, conf, _kind = await ocr.recognize({"page": 0, "bbox": [0, 0, 10, 10], "slice_path": str(png)}, {})
    assert text == "some dimension text"
    assert conf == 0.4


async def test_recognize_confidence_clamped(tmp_path):
    png = tmp_path / "s.png"
    png.write_bytes(b"\x89PNG stub")

    def handler(request: httpx.Request) -> httpx.Response:
        content = '{"text": "x", "confidence": 1.7, "kind": "annotation"}'
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    ocr = make_ocr(handler)
    _, conf, _ = await ocr.recognize({"page": 0, "bbox": [0, 0, 10, 10], "slice_path": str(png)}, {})
    assert conf == 1.0


def test_callback_signature_and_send():
    cfg = AppConfig(callback=CallbackConfig(key="secret-key", max_retries=1))
    sent = {}

    def handler(request: httpx.Request) -> httpx.Response:
        sent["body"] = request.read()
        sent["sig"] = request.headers["X-Fusion-Parser-Signature"]
        sent["event"] = request.headers["X-Fusion-Parser-Event"]
        return httpx.Response(200)

    class FakeTask:
        task_id = "tsk_x"
        status = "done"
        callback_url = "http://127.0.0.1:9/consume"
        error = None

    sender = CallbackSender(
        cfg, client=httpx.AsyncClient(base_url="http://127.0.0.1:9", transport=httpx.MockTransport(handler))
    )
    ok = asyncio.run(sender.send(FakeTask(), {"slices": 3}, "/v1/tasks/tsk_x/result"))
    assert ok
    assert sent["sig"].startswith("sha256=")
    assert sent["sig"] == f"sha256={sign_body(sent['body'], 'secret-key')}"
    assert sent["event"] == "task.done"


def test_stats_from_result(tmp_path):
    result = tmp_path / "r.json"
    result.write_text('{"stats": {"slices_total": 7}}')
    assert stats_from_result(result) == {"slices_total": 7}
    assert stats_from_result(tmp_path / "missing.json") == {}


def _make_fallback_ocr(handler, cloud_fallback, cloud_model="gpt-4o-vision", threshold=0.6):
    cfg = AppConfig(
        gateway=GatewayConfig(base_url="http://127.0.0.1:11432"),
        ocr=OcrConfig(
            model="local-vlm", conf_threshold=threshold, cloud_fallback=cloud_fallback, cloud_model=cloud_model
        ),
        api_key="test-key",
    )
    client = GatewayOcrClient(cfg)
    client._client = httpx.AsyncClient(base_url="http://127.0.0.1:11432", transport=httpx.MockTransport(handler))
    return client


async def test_cloud_fallback_reocgs_low_confidence(tmp_path):
    import json as _json

    png = tmp_path / "s.png"
    png.write_bytes(b"\x89PNG stub")
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        model = _json.loads(request.read())["model"]
        calls.append(model)
        conf = 0.3 if model == "local-vlm" else 0.95
        content = _json.dumps({"text": "fixed text", "confidence": conf, "kind": "annotation"})
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    ocr = _make_fallback_ocr(handler, cloud_fallback=True)
    text, conf, _ = await ocr.recognize(
        {"page": 0, "bbox": [0, 0, 10, 10], "slice_path": str(png), "slice_id": "slc_0_0"}, {}
    )
    assert calls == ["local-vlm", "gpt-4o-vision"]  # cloud second pass happened
    assert text == "fixed text" and conf == 0.95  # better cloud result wins


async def test_no_cloud_fallback_when_disabled_or_high_confidence(tmp_path):
    import json as _json

    png = tmp_path / "s.png"
    png.write_bytes(b"\x89PNG stub")
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        model = _json.loads(request.read())["model"]
        calls.append(model)
        conf = 0.95 if model == "local-vlm" else 0.99
        content = _json.dumps({"text": "t", "confidence": conf, "kind": "annotation"})
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    # disabled: single call
    ocr = _make_fallback_ocr(handler, cloud_fallback=False)
    await ocr.recognize({"page": 0, "bbox": [0, 0, 10, 10], "slice_path": str(png)}, {})
    assert calls == ["local-vlm"]

    # enabled but high confidence: no second pass
    calls.clear()
    ocr = _make_fallback_ocr(handler, cloud_fallback=True)
    await ocr.recognize({"page": 0, "bbox": [0, 0, 10, 10], "slice_path": str(png)}, {})
    assert calls == ["local-vlm"]
