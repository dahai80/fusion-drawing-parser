import hashlib
import logging
import os
import time

import httpx
from fusion_core.http_client import get_async_client

logger = logging.getLogger(__name__)

_CACHE_TTL = 15.0
_VERIFY_TIMEOUT = 5.0
_TENANT_RE_MAX = 128


class IdentityClient:
    def __init__(self, base_url: str, service_token: str | None = None):
        self.base_url = base_url.rstrip("/")
        self.service_token = service_token or os.environ.get("FUSION_IDENTITY_SERVICE_TOKEN", "")
        self._cache: dict[str, tuple[float, dict | None]] = {}

    async def verify(self, token: str) -> dict | None:
        if not self.service_token:
            logger.warning("identity service token missing, denying request (fail-closed)")
            return None
        cache_key = hashlib.sha256(token.encode()).hexdigest()
        now = time.monotonic()
        cached = self._cache.get(cache_key)
        if cached and now - cached[0] < _CACHE_TTL:
            return cached[1]
        claims = await self._call_verify(token)
        self._cache[cache_key] = (now, claims)
        return claims

    async def _call_verify(self, token: str) -> dict | None:
        client: httpx.AsyncClient = get_async_client(
            self.base_url, timeout=_VERIFY_TIMEOUT, headers={"Authorization": f"Bearer {self.service_token}"}
        )
        try:
            resp = await client.post("/api/v1/auth/verify", json={"token": token})
        except httpx.HTTPError as exc:
            logger.warning("identity unreachable, denying (fail-closed): %s", exc)
            return None
        if resp.status_code != 200:
            logger.warning("identity verify returned %s, denying", resp.status_code)
            return None
        try:
            claims = resp.json()
        except ValueError:
            logger.warning("identity verify returned non-JSON body, denying")
            return None
        if not isinstance(claims, dict):
            return None
        if claims.get("revoked"):
            return None
        if claims.get("tenant_status") not in (None, "", "active"):
            return None
        tid = claims.get("tid")
        if not isinstance(tid, str) or not tid or len(tid) > _TENANT_RE_MAX:
            return None
        return claims

    @staticmethod
    def tenant_id_valid(tid: str) -> bool:
        if not tid or len(tid) > _TENANT_RE_MAX:
            return False
        return all(c.isascii() and (c.isalnum() or c in "-_:.") for c in tid)
