import hashlib
import hmac
import ipaddress
import json
import logging
import socket
from pathlib import Path
from urllib.parse import urlparse

import httpx
from fusion_core.http_client import get_async_client, with_retry

logger = logging.getLogger(__name__)


class CallbackRejected(Exception):
    pass


def _url_ip_allowed(url: str, allowed_networks: list[str]) -> bool:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return False
    host = parsed.hostname
    if not host:
        return False
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror:
        logger.warning("callback host unresolvable: %s", host)
        return False
    networks = [ipaddress.ip_network(n) for n in allowed_networks]
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not any(ip in net for net in networks):
            logger.warning("callback ip %s outside allowed networks", ip)
            return False
    return True


def sign_body(body: bytes, key: str) -> str:
    return hmac.new(key.encode(), body, hashlib.sha256).hexdigest()


class CallbackSender:
    def __init__(self, cfg, client: httpx.AsyncClient | None = None):
        self.cfg = cfg
        self.key = cfg.callback.key
        self._injected_client = client

    def build_payload(self, task, stats: dict, result_url: str) -> bytes:
        payload = {
            "task_id": task.task_id,
            "status": task.status,
            "stats": stats,
            "result_url": result_url,
        }
        return json.dumps(payload, ensure_ascii=False).encode()

    async def send(self, task, stats: dict, result_url: str) -> bool:
        if not task.callback_url:
            return False
        if not self.key:
            logger.error("callback requested but FUSION_CLIENT_KEY not set, task=%s", task.task_id)
            return False
        if not _url_ip_allowed(task.callback_url, self.cfg.callback.allowed_networks):
            logger.warning("callback url rejected by network allowlist, task=%s", task.task_id)
            return False
        body = self.build_payload(task, stats, result_url)
        signature = sign_body(body, self.key)
        headers = {
            "Content-Type": "application/json",
            "X-Fusion-Parser-Signature": f"sha256={signature}",
            "X-Fusion-Parser-Event": "task.done" if task.status == "done" else "task.failed",
        }

        async def _post() -> httpx.Response:
            # get_async_client is sync (pooled factory) — do NOT await it
            client = self._injected_client or get_async_client(task.callback_url)
            return await client.post(task.callback_url, content=body, headers=headers)

        try:
            resp = await with_retry(_post, retries=self.cfg.callback.max_retries)
        except Exception as exc:
            logger.error("callback failed after retries, task=%s err=%s", task.task_id, exc)
            return False
        if resp.status_code >= 400:
            logger.error("callback endpoint returned %s, task=%s", resp.status_code, task.task_id)
            return False
        logger.info("callback delivered, task=%s status=%s", task.task_id, task.status)
        return True


def stats_from_result(result_path: str | Path | None) -> dict:
    if not result_path or not Path(result_path).exists():
        return {}
    try:
        data = json.loads(Path(result_path).read_text())
        return data.get("stats", {})
    except (OSError, json.JSONDecodeError):
        return {}
