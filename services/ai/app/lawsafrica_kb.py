"""Live search of the Laws.Africa Knowledge Bases (Kenyan legislation and
judgment summaries). Docs: developers.laws.africa/knowledge-bases.

The query leaves the server, so it goes through privacy/outbound.py first and is
never sent if the firm's recorded names cannot be loaded. Search failures never
break research: they just add no results.

The free Sandbox plan allows 100 calls a day and 30 a minute, and is meant for
prototyping, not production.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Optional

import httpx

from . import db as dbx
from .ingestion.source_policy import ingestion_client
from .logging_setup import log
from .privacy.outbound import scrub_query

BASE = "https://api.laws.africa/ai/v1/knowledge-bases"
CACHE_SECONDS = 600
CACHE_SIZE = 200
TIMEOUT = 8.0


class KnowledgeBaseSearch:
    def __init__(self, token: str, codes: str = "", http: Optional[httpx.AsyncClient] = None) -> None:
        self.headers = {"Authorization": f"Bearer {token}"}
        self.codes = [c.strip() for c in codes.split(",") if c.strip()]
        self.http = http or ingestion_client("Advocatus-research/1.0")
        self._blocked_until = 0.0
        self._cache: dict[tuple, tuple[float, list]] = {}

    async def _request(self, method: str, url: str, **kw: Any) -> Any:
        if time.monotonic() < self._blocked_until:
            return None
        resp = await self.http.request(method, url, headers=self.headers, timeout=TIMEOUT, **kw)
        if resp.status_code == 429:
            wait = resp.headers.get("Retry-After", "")
            self._blocked_until = time.monotonic() + (int(wait) if wait.isdigit() else 60)
            log().warning("laws.africa quota used up; pausing for %s s", wait or 60)
            return None
        resp.raise_for_status()
        return resp.json()

    async def _kenyan_codes(self) -> list[str]:
        if not self.codes:
            data = await self._request("GET", BASE) or {}
            self.codes = [k["code"] for k in data.get("results", [])
                          if "ke" in k.get("code", "").split("-")]
            if data and not self.codes:
                log().warning("laws.africa: no Kenyan knowledge base on this account; choose Kenya "
                              "as the API country, or set LAWS_AFRICA_KB_CODES")
        return self.codes

    async def _retrieve(self, code: str, text: str, top_k: int, include_repealed: bool) -> list:
        body: dict = {"text": text, "top_k": top_k}
        if code.startswith("legislation"):
            body["filters"] = {"principal": True} if include_repealed else \
                {"principal": True, "repealed": False}
        key = (code, text, top_k, include_repealed)
        hit = self._cache.get(key)
        if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
            return hit[1]
        data = await self._request("POST", f"{BASE}/{code}/retrieve", json=body)
        if data is None:
            return []
        if len(self._cache) >= CACHE_SIZE:
            self._cache.pop(next(iter(self._cache)))
        self._cache[key] = (time.monotonic(), data.get("results", []))
        return self._cache[key][1]

    async def search(self, pool, tenant_id: str, query: str, top_k: int,
                     include_repealed: bool = False) -> list[list[dict]]:
        """One ranked result list per knowledge base."""
        try:
            async with dbx.tenant_tx(pool, tenant_id) as conn:
                names = await dbx.firm_names(conn, tenant_id)
            text = scrub_query(query, names)
            if not text:
                return []
            codes = await self._kenyan_codes()
            found = await asyncio.gather(
                *(self._retrieve(c, text, top_k, include_repealed) for c in codes),
                return_exceptions=True)
        except Exception as exc:  # outside search must never break research
            log().warning("laws.africa search skipped: %s", type(exc).__name__)
            return []
        for code, result in zip(codes, found):
            if isinstance(result, BaseException):
                log().warning("laws.africa %s failed: %s", code, type(result).__name__)
        return [r for r in found if isinstance(r, list)]
