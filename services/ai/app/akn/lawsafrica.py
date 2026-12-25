"""Kenya Law legislation from the Laws.Africa Content API (licensed, Akoma Ntoso).

Kenya Law's own robots.txt directs API and bulk users here. Needs an API token
from platform.laws.africa (LAWS_AFRICA_API_TOKEN) on a plan that includes Kenya.

    python -m app.akn.lawsafrica            # changes since the last sync
    python -m app.akn.lawsafrica --full     # everything (uses many API calls)

API facts used (OpenAPI at https://api.laws.africa/v3/schema, read 2026-12-22):
  GET /v3/places/{code}/work-expressions?updated_at__gte=&page_size=  -> {count,next,previous,results}
  GET /v3/{expression_frbr_uri}.xml                                     -> Akoma Ntoso XML
  Authorization: Bearer <token>; HTTP 429 carries Retry-After (seconds).

API calls are metered, so an expression already stored is never fetched again.
"""
from __future__ import annotations

import argparse
import asyncio
import random
from datetime import date, datetime, timezone
from typing import AsyncIterator, Optional

import httpx

from .. import db as dbx
from ..config import load as load_config
from ..embeddings import EmbeddingProvider, make_embedder
from ..ingestion.source_policy import ingestion_client
from ..logging_setup import log
from ..rag.graph_sync import sync_after_load
from .parser import AknParseError, parse_akn
from .store import doc_id_for, upsert_akn

BASE = "https://api.laws.africa/v3"
PAGE_SIZE = 100


class LawsAfricaError(RuntimeError):
    pass


class LawsAfricaClient:
    def __init__(self, token: str, http: httpx.AsyncClient, base: str = BASE,
                 max_retries: int = 6) -> None:
        if not token:
            raise LawsAfricaError("LAWS_AFRICA_API_TOKEN is not set")
        self.base = base.rstrip("/")
        self.http = http
        self.headers = {"Authorization": f"Bearer {token}"}
        self.max_retries = max_retries
        self.calls = 0

    async def _get(self, url: str, params: Optional[dict] = None, accept: str = "application/json"):
        for attempt in range(self.max_retries + 1):
            self.calls += 1
            resp = await self.http.get(url, params=params, headers={**self.headers, "Accept": accept},
                                       timeout=60)
            if resp.status_code == 429 or resp.status_code >= 500:
                if attempt == self.max_retries:
                    break
                retry_after = resp.headers.get("Retry-After", "")
                wait = float(retry_after) if retry_after.replace(".", "", 1).isdigit() \
                    else min(60.0, 2 ** attempt) + random.random()
                log().warning("laws.africa %s -> %s; waiting %.0fs", url, resp.status_code, wait)
                await asyncio.sleep(wait)
                continue
            if resp.status_code in (401, 403):
                raise LawsAfricaError(f"laws.africa refused the token ({resp.status_code}); check the "
                                      "key and that the plan includes this country")
            resp.raise_for_status()
            return resp
        raise LawsAfricaError(f"laws.africa {url}: still failing after {self.max_retries} retries")

    async def work_expressions(self, place: str, updated_since: Optional[datetime] = None,
                               ) -> AsyncIterator[dict]:
        params: Optional[dict] = {"page_size": PAGE_SIZE}
        if updated_since:
            params["updated_at__gte"] = updated_since.isoformat()
        url: Optional[str] = f"{self.base}/places/{place}/work-expressions"
        while url:
            data = (await self._get(url, params)).json()
            for item in data.get("results", []):
                yield item
            url, params = data.get("next"), None      # "next" already carries the query

    async def expression_xml(self, expression_frbr_uri: str) -> bytes:
        if not expression_frbr_uri.startswith("/akn/"):
            raise LawsAfricaError(f"not an AKN expression URI: {expression_frbr_uri!r}")
        resp = await self._get(f"{self.base}{expression_frbr_uri}.xml", accept="application/xml")
        return resp.content


def _repeal(item: dict) -> tuple[bool, Optional[date]]:
    """(repealed?, date if the source gives a valid one)."""
    repeal = item.get("repeal")
    if not repeal:
        return False, None
    raw = repeal.get("date") if isinstance(repeal, dict) else None
    try:
        return True, date.fromisoformat(raw[:10]) if raw else None
    except ValueError:
        return True, None


async def sync(pool, embedder: EmbeddingProvider, client: LawsAfricaClient, place: str = "ke",
               full: bool = False) -> dict:
    source = f"lawsafrica:{place}"
    since = None if full else await dbx.get_watermark(pool, source)
    started = datetime.now(timezone.utc)
    report = {"since": since.isoformat() if since else None, "seen": 0, "loaded": 0,
              "unchanged": 0, "skipped": 0, "errors": []}
    async for item in client.work_expressions(place, since):
        report["seen"] += 1
        expr = item.get("expression_frbr_uri") or ""
        if item.get("stub") or not expr:
            report["skipped"] += 1                     # metadata only, no text
            continue
        repealed, repealed_on = _repeal(item)
        async with pool.acquire() as conn:
            stored = await conn.fetchrow(
                "SELECT akn_expression_uri, status FROM public_documents WHERE doc_id = $1",
                doc_id_for(item.get("frbr_uri") or ""))
        if stored and stored["akn_expression_uri"] == expr and \
                stored["status"] == ("repealed" if repealed else "current"):
            report["unchanged"] += 1                   # don't spend an API call
            continue
        try:
            doc = parse_akn(await client.expression_xml(expr))
            async with pool.acquire() as conn:
                await upsert_akn(conn, doc, embedder, canonical_url=item.get("url", ""),
                                 source_url=item.get("url", ""), repealed=repealed,
                                 repealed_date=repealed_on)
            report["loaded"] += 1
        except (AknParseError, httpx.HTTPError, LawsAfricaError) as exc:
            report["errors"].append(f"{expr}: {exc}")
            log().warning("laws.africa: %s failed: %s", expr, exc)
    if not report["errors"]:
        # Only advance when every change was applied, so a failure is retried.
        await dbx.set_watermark(pool, source, started)
    report["api_calls"] = client.calls
    return report


async def main() -> None:
    ap = argparse.ArgumentParser(description="Sync Kenya legislation from Laws.Africa")
    ap.add_argument("--full", action="store_true", help="ignore the last sync time")
    ap.add_argument("--place", default=None, help="place code (default LAWS_AFRICA_PLACE or ke)")
    args = ap.parse_args()
    cfg = load_config()
    pool = await dbx.init_pool(cfg.database_url)
    try:
        async with ingestion_client("Advocatus-ingest/1.0") as http:
            client = LawsAfricaClient(cfg.laws_africa_api_token, http)
            report = await sync(pool, make_embedder(cfg), client,
                                args.place or cfg.laws_africa_place, args.full)
        print(report)
        await sync_after_load(cfg, pool)
    finally:
        await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
