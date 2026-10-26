import base64
import logging
import time
from pathlib import Path
from typing import Any

import httpx
from fusion_core.http_client import get_async_client
from fusion_core.parse import parse_llm_json

logger = logging.getLogger(__name__)

# PRD §M3-4: transient gateway failures (timeout / network / 429/500/503) retry
# this many times with backoff before the task suspends; 502 cold-start keeps
# its own deadline-based loop.
MAX_TRANSIENT_RETRIES = 3

# PRD §M3-2: prompt template set version — bump when any packaged prompt
# changes semantics; recorded in result params for output provenance.
PROMPT_VERSION = 1

_PACKAGED_PROMPTS = Path(__file__).resolve().parent.parent / "prompts"

_BUILTIN_PROMPT = """You are an engineering-drawing OCR engine.
Read the drawing slice image and extract ALL text content.
Recognize: dimension numbers, annotations, legend text, technical notes, title-bar fields, handwritten marks.
Rules:
- Output ONLY a JSON object:
  {"text": "<all recognized text, one item per line>", "confidence": <0.0-1.0>,
   "kind": "annotation|dimension|legend|note|title_bar"}
- Never invent content; empty image areas -> {"text": "", "confidence": 1.0}
- Lower your confidence for blurry, handwritten, or line-occluded text.
{context}"""


class GatewayOcrError(Exception):
    pass


class GatewayOcrClient:
    """VLM OCR via fusion-gateway (:11432). Never calls fusion-mlx :11434 directly."""

    def __init__(self, cfg):
        self.base_url = cfg.gateway.base_url.rstrip("/")
        self.model = cfg.ocr.model
        self.api_key = cfg.api_key
        self.deadline_s = cfg.ocr.cold_start_deadline_s
        self.cloud_fallback = cfg.ocr.cloud_fallback
        self.cloud_model = cfg.ocr.cloud_model
        self.conf_threshold = cfg.ocr.conf_threshold
        self.prompt_template = self._load_prompt(cfg.prompts_dir, "drawing_ocr.txt", _BUILTIN_PROMPT)
        self.table_prompt = self._load_prompt(cfg.prompts_dir, "drawing_table.txt", self._TABLE_PROMPT)
        self.title_bar_prompt = self._load_prompt(cfg.prompts_dir, "drawing_title_bar.txt", self._TITLE_BAR_PROMPT)
        logger.info(
            "prompt templates loaded version=%d override_dir=%s", PROMPT_VERSION, cfg.prompts_dir or "<packaged>"
        )
        self._client = None  # lazy: get_async_client needs a running event loop

    @staticmethod
    def _load_prompt(prompts_dir: str, name: str, fallback: str) -> str:
        # domain override dir wins (PRD §M3-2), then the packaged template
        if prompts_dir:
            p = Path(prompts_dir) / name
            if p.exists():
                return p.read_text()
        packaged = _PACKAGED_PROMPTS / name
        if packaged.exists():
            return packaged.read_text()
        return fallback

    def _prompt(self, page: int, bbox: list[int]) -> str:
        # str.replace, not .format: the template contains literal JSON braces
        return self.prompt_template.replace(
            "{context}", f"Context: page {page}, pixel bbox {bbox}. OCR confidence must reflect legibility."
        )

    async def recognize(self, slice_meta: dict[str, Any], params: dict[str, Any]) -> tuple[str, float, str]:
        # PRD §7: per-request overrides (validated at the API layer) win over config
        model = str(params.get("model", self.model))
        conf_threshold = float(params.get("conf_threshold", self.conf_threshold))
        cloud_fallback = bool(params.get("cloud_fallback", self.cloud_fallback))
        image_b64 = base64.b64encode(Path(slice_meta["slice_path"]).read_bytes()).decode()
        payload = self._vision_payload(self._prompt(slice_meta["page"], slice_meta["bbox"]), image_b64, model)
        body = await self._chat(payload)
        text, conf, kind = self._parse_choice(body)
        # PRD §M3-5: low-confidence slices get a second pass through the cloud model
        # (billing path — only when cloud_fallback is explicitly enabled). Still via
        # the gateway, never direct.
        if cloud_fallback and self.cloud_model and conf < conf_threshold and self.cloud_model != model:
            logger.info(
                "cloud fallback re-OCR slice=%s conf=%.2f model=%s", slice_meta["slice_id"], conf, self.cloud_model
            )
            cloud_payload = self._vision_payload(self._prompt(slice_meta["page"], slice_meta["bbox"]), image_b64)
            cloud_payload["model"] = self.cloud_model
            cloud_body = await self._chat(cloud_payload)
            cloud_text, cloud_conf, cloud_kind = self._parse_choice(cloud_body)
            if cloud_conf > conf:
                text, conf, kind = cloud_text, cloud_conf, cloud_kind
        return text, conf, kind

    _TABLE_PROMPT = """You are an engineering-drawing table extractor. The image contains a material/parameter table.
Output ONLY a JSON object:
{"table": {"header": ["col1", ...], "rows": [["cell", ...], ...]}, "confidence": <0.0-1.0>}
Rules: preserve row/column order; unreadable cells -> null (never invent);
non-table image -> {"table": null, "confidence": 1.0}."""

    _TITLE_BAR_PROMPT = """You are an engineering-drawing title-bar reader. Extract the title-bar fields.
Output ONLY a JSON object:
{"project_name": "<str or null>", "drawing_no": "<str or null>", "version": "<str or null>", "confidence": <0.0-1.0>}
Never invent values; illegible field -> null with lowered confidence."""

    async def recognize_table(self, slice_meta: dict[str, Any], params: dict[str, Any]) -> tuple[dict | None, float]:
        image_b64 = base64.b64encode(Path(slice_meta["slice_path"]).read_bytes()).decode()
        payload = self._vision_payload(self.table_prompt, image_b64)
        body = await self._chat(payload)
        try:
            data = parse_llm_json(body["choices"][0]["message"]["content"])
        except (GatewayOcrError, KeyError, IndexError, TypeError, ValueError) as exc:
            logger.warning("table extraction unparseable: %s", exc)
            return None, 0.0
        conf = max(0.0, min(1.0, float(data.get("confidence", 0.0))))
        return data.get("table"), conf

    async def recognize_title_bar(
        self, slice_meta: dict[str, Any], params: dict[str, Any]
    ) -> tuple[dict | None, float]:
        image_b64 = base64.b64encode(Path(slice_meta["slice_path"]).read_bytes()).decode()
        payload = self._vision_payload(self.title_bar_prompt, image_b64)
        body = await self._chat(payload)
        try:
            data = parse_llm_json(body["choices"][0]["message"]["content"])
        except (GatewayOcrError, KeyError, IndexError, TypeError, ValueError) as exc:
            logger.warning("title-bar extraction unparseable: %s", exc)
            return None, 0.0
        conf = max(0.0, min(1.0, float(data.get("confidence", 0.0))))
        return data, conf

    def _vision_payload(self, prompt: str, image_b64: str, model: str | None = None) -> dict[str, Any]:
        return {
            "model": model or self.model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{image_b64}"}},
                        {"type": "text", "text": prompt},
                    ],
                }
            ],
            "temperature": 0,
            "max_tokens": 2048,
        }

    async def _chat(self, payload: dict[str, Any]) -> dict[str, Any]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        started = time.monotonic()
        attempt = 0
        transient = 0
        if self._client is None:
            self._client = get_async_client(self.base_url, timeout=120.0)
        while True:
            attempt += 1
            try:
                resp = await self._client.post("/v1/chat/completions", json=payload, headers=headers)
            except httpx.HTTPError as exc:
                # PRD §M3-4: timeouts/network errors back off and retry 3 times;
                # still inside the cold-start deadline the loop keeps going.
                transient += 1
                if transient > MAX_TRANSIENT_RETRIES or time.monotonic() - started > self.deadline_s:
                    raise GatewayOcrError(f"gateway unreachable after {transient - 1} retries: {exc}") from exc
                logger.warning(
                    "gateway call failed (attempt %d/%d), retrying: %s", transient, MAX_TRANSIENT_RETRIES, exc
                )
                await _backoff(transient)
                continue
            if resp.status_code == 502:
                # fusion-mlx cold-start window: model weights loading, retry until deadline
                if time.monotonic() - started > self.deadline_s:
                    raise GatewayOcrError(f"gateway 502 beyond cold-start deadline {self.deadline_s}s")
                logger.info("gateway 502 (cold start?), retrying attempt=%d", attempt)
                await _backoff(attempt)
                continue
            if resp.status_code in (429, 500, 503):
                # transient server-side pressure: same 3-retry budget as network errors
                transient += 1
                if transient > MAX_TRANSIENT_RETRIES:
                    raise GatewayOcrError(f"gateway returned {resp.status_code} after retries: {resp.text[:200]}")
                logger.warning(
                    "gateway %d (attempt %d/%d), retrying", resp.status_code, transient, MAX_TRANSIENT_RETRIES
                )
                await _backoff(transient)
                continue
            if resp.status_code != 200:
                raise GatewayOcrError(f"gateway returned {resp.status_code}: {resp.text[:200]}")
            return resp.json()

    @staticmethod
    def _parse_choice(body: dict[str, Any]) -> tuple[str, float, str]:
        try:
            content = body["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise GatewayOcrError(f"unexpected gateway response shape: {str(body)[:200]}") from exc
        try:
            data = parse_llm_json(content)
        except ValueError:
            # non-JSON prose: treat the whole content as recognized text, low confidence
            logger.warning("OCR output not JSON, accepting raw text at low confidence")
            return content.strip(), 0.4, "annotation"
        text = str(data.get("text", "")).strip()
        confidence = float(data.get("confidence", 0.0))
        kind = str(data.get("kind", "annotation"))
        if not 0.0 <= confidence <= 1.0:
            logger.warning("confidence out of range %s, clamping", confidence)
            confidence = max(0.0, min(1.0, confidence))
        return text, confidence, kind


async def _backoff(attempt: int) -> None:
    import asyncio

    await asyncio.sleep(min(2**attempt, 10))
