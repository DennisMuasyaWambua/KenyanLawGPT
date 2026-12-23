"""Laws.Africa client against a fake API (no network)."""
import asyncio
import os

import httpx
import pytest

from app.akn.lawsafrica import LawsAfricaClient, LawsAfricaError, _repeal, sync
from tests.test_akn import CONSTITUTION

EXPR = "/akn/ke/act/2010/constitution/eng@2010-09-03"


def item(**kw):
    base = {"frbr_uri": "/akn/ke/act/2010/constitution", "expression_frbr_uri": EXPR,
            "url": "https://api.laws.africa/v3/akn/ke/act/2010/constitution", "stub": False,
            "repeal": None, "title": "Constitution of Kenya"}
    return {**base, **kw}


class FakeApi:
    def __init__(self, pages, throttle_first=False, status=200):
        self.pages, self.throttle_first, self.status = pages, throttle_first, status
        self.requests = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status != 200:
            return httpx.Response(self.status)
        if self.throttle_first and len(self.requests) == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        path = request.url.path
        if path.endswith(".xml"):
            return httpx.Response(200, content=CONSTITUTION)
        page = int(request.url.params.get("page", "1"))
        nxt = (f"https://api.laws.africa/v3/places/ke/work-expressions?page={page + 1}&page_size=100"
               if page < len(self.pages) else None)
        return httpx.Response(200, json={"count": sum(map(len, self.pages)), "next": nxt,
                                         "previous": None, "results": self.pages[page - 1]})


def client_for(api):
    return LawsAfricaClient("tok-123", httpx.AsyncClient(transport=httpx.MockTransport(api)))


def test_lists_all_pages_with_bearer_auth_and_since_filter():
    from datetime import datetime, timezone

    api = FakeApi([[item(title="a")], [item(title="b")]])

    async def go():
        c = client_for(api)
        since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        return [i["title"] async for i in c.work_expressions("ke", since)]

    assert asyncio.run(go()) == ["a", "b"]
    first = api.requests[0]
    assert first.headers["Authorization"] == "Bearer tok-123"
    assert first.url.path == "/v3/places/ke/work-expressions"
    assert first.url.params["updated_at__gte"].startswith("2026-01-01")
    assert api.requests[1].url.params["page"] == "2"


def test_waits_out_a_429_then_continues(monkeypatch):
    api = FakeApi([[item()]], throttle_first=True)

    async def go():
        return [i async for i in client_for(api).work_expressions("ke")]

    assert len(asyncio.run(go())) == 1 and len(api.requests) == 2


@pytest.mark.parametrize("status", [401, 403])
def test_refused_token_is_a_clear_error(status):
    async def go():
        return [i async for i in client_for(FakeApi([], status=status)).work_expressions("ke")]

    with pytest.raises(LawsAfricaError, match="refused the token"):
        asyncio.run(go())


def test_fetches_expression_xml_and_rejects_other_paths():
    api = FakeApi([])

    async def go():
        c = client_for(api)
        xml = await c.expression_xml(EXPR)
        with pytest.raises(LawsAfricaError):
            await c.expression_xml("https://elsewhere.example/x")
        return xml

    assert asyncio.run(go()) == CONSTITUTION
    assert api.requests[0].url.path == f"/v3{EXPR}.xml"


def test_missing_token_refused():
    with pytest.raises(LawsAfricaError):
        LawsAfricaClient("", httpx.AsyncClient())


def test_repeal_parsing():
    assert _repeal({"repeal": None}) == (False, None)
    assert _repeal({"repeal": {"date": "2020-05-01"}})[1].isoformat() == "2020-05-01"
    assert _repeal({"repeal": {"date": None}}) == (True, None)


@pytest.mark.skipif(os.environ.get("WAKILI_INTEGRATION") != "1", reason="needs Postgres")
def test_sync_loads_then_skips_unchanged_and_records_repeal():
    from app import db as dbx
    from app.akn.store import doc_id_for
    from app.config import load
    from app.embeddings import HashingEmbedder

    async def go():
        pool = await dbx.init_pool(load().database_url)
        emb = HashingEmbedder(1024)
        try:
            async with pool.acquire() as conn:
                await conn.execute("DELETE FROM public_documents WHERE doc_id = $1",
                                   doc_id_for("/akn/ke/act/2010/constitution"))
                await conn.execute("DELETE FROM public.ingestion_watermark WHERE source_type = 'lawsafrica:ke'")
            api = FakeApi([[item(), item(frbr_uri="/akn/ke/act/1999/1", expression_frbr_uri="", stub=True)]])
            first = await sync(pool, emb, client_for(api), full=False)
            xml_calls = sum(r.url.path.endswith(".xml") for r in api.requests)
            api2 = FakeApi([[item()]])
            second = await sync(pool, emb, client_for(api2))
            api3 = FakeApi([[item(repeal={"date": "2030-01-01"})]])
            third = await sync(pool, emb, client_for(api3))
            async with pool.acquire() as conn:
                row = await conn.fetchrow("SELECT status, repealed_date FROM public_documents WHERE doc_id = $1",
                                          doc_id_for("/akn/ke/act/2010/constitution"))
            return first, xml_calls, second, api2, third, row
        finally:
            await pool.close()

    first, xml_calls, second, api2, third, row = asyncio.run(go())
    assert first["loaded"] == 1 and first["skipped"] == 1 and xml_calls == 1 and not first["errors"]
    assert second["unchanged"] == 1 and not any(r.url.path.endswith(".xml") for r in api2.requests)
    assert "updated_at__gte" in api2.requests[0].url.params       # incremental after the first sync
    assert third["loaded"] == 1 and row["status"] == "repealed" and str(row["repealed_date"]) == "2030-01-01"
