"""Query stripping and the Knowledge Base search, against a fake API."""
import asyncio
import contextlib
import json

import httpx
import pytest

from app import lawsafrica_kb as kb
from app.privacy.outbound import MAX_CHARS, scrub_query
from app.retrieval import _kb_chunks

NAMES = ["Wanjiku Njeri Mwangi", "Acme Traders Limited", "Baby Otieno", "Kenya Commercial Bank"]


@pytest.mark.parametrize("query,secrets", [
    ("Can wanjiku be evicted by ACME TRADERS without notice?", ["wanjiku", "acme", "traders"]),
    ("Mrs. Mwangi's tenancy termination notice", ["mwangi"]),
    ("Is otieno liable for the debt", ["otieno"]),
    # Nobody has recorded these; they are caught because they are capitalised.
    ("Safaricom dismissed Kiprono Rotich in Eldoret without a hearing",
     ["safaricom", "kiprono", "rotich", "eldoret"]),
    ("DAVID KILONZO unfair dismissal claim", ["david", "kilonzo"]),
    ("dismissal of employee ID No. 23456789, phone 0712345678, mail a.b@x.co.ke, KRA A001234567Z",
     ["23456789", "0712345678", "a.b@x", "a001234567z"]),
    ("land title Nairobi/Block 12/345 vehicle KDA 123X loan of KES 4,500,000 on 12/03/2024",
     ["12/345", "123x", "4,500,000", "12/03/2024", "kda"]),
    ("appeal in ELC 45 of file WM-2024-017 for eviction", ["45", "wm-2024", "017", "elc"]),
])
def test_client_details_never_survive(query, secrets):
    sent = scrub_query(query, NAMES).lower()
    for secret in secrets:
        assert secret not in sent, sent


def test_the_legal_question_survives():
    sent = scrub_query("What does Section 45(2) of the Employment Act, 2007 and Article 41 of the "
                       "Constitution say about unfair termination by Acme Traders?", NAMES)
    for kept in ("Section 45(2)", "Employment Act", "2007", "Article 41", "Constitution",
                 "unfair termination"):
        assert kept in sent, sent


def test_nothing_useful_left_means_nothing_sent():
    assert scrub_query("Wanjiku Mwangi 0712345678", NAMES) == ""
    assert len(scrub_query("unfair dismissal " * 100, [])) <= MAX_CHARS


class _Conn:
    async def fetch(self, *_):
        return [{"name": "Wanjiku Mwangi"}]


def _with_names(monkeypatch, fail=False):
    @contextlib.asynccontextmanager
    async def tx(_pool, _tenant):
        if fail:
            raise ConnectionError("database down")
        yield _Conn()

    monkeypatch.setattr(kb.dbx, "tenant_tx", tx)


def _api(seen, status=200):
    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if status != 200:
            return httpx.Response(status, headers={"Retry-After": "900"})
        if request.method == "GET":
            return httpx.Response(200, json={"results": [
                {"code": "legislation-ke"}, {"code": "judgments-ke"}, {"code": "legislation-za"}]})
        return httpx.Response(200, json={"results": [{
            "content": {"text": "An employer shall not terminate unfairly."},
            "metadata": {"title": "Employment Act", "work_frbr_uri": "/akn/ke/act/2007/11",
                         "portion_title": "Section 45", "portion_id": "sec_45",
                         "portion_public_url": "https://example.test/#sec_45"}, "score": 0.2}]})
    return kb.KnowledgeBaseSearch("tok", http=httpx.AsyncClient(
        transport=httpx.MockTransport(handle)))


def test_search_sends_only_the_stripped_query_to_kenyan_bases(monkeypatch):
    _with_names(monkeypatch)
    seen: list = []
    search = _api(seen)

    async def go():
        q = "Was Wanjiku unfairly dismissed?"
        first = await search.search(None, "t", q, 5)
        await search.search(None, "t", q, 5)          # cached: no more calls
        return first

    lists = asyncio.run(go())
    posts = [r for r in seen if r.method == "POST"]
    assert sorted(r.url.path.split("/")[-2] for r in posts) == ["judgments-ke", "legislation-ke"]
    assert all(b"Wanjiku" not in r.content for r in seen)
    bodies = {r.url.path.split("/")[-2]: json.loads(r.content) for r in posts}
    assert bodies["legislation-ke"]["filters"] == {"principal": True, "repealed": False}
    assert "filters" not in bodies["judgments-ke"]
    chunk = _kb_chunks(lists)[0]
    assert (chunk.source_type, chunk.citation, chunk.score) == \
        ("PUBLIC", "Employment Act, Section 45", 1.0)


def test_no_names_no_request(monkeypatch):
    _with_names(monkeypatch, fail=True)
    seen: list = []
    assert asyncio.run(_api(seen).search(None, "t", "unfair dismissal remedies", 5)) == []
    assert seen == []


def test_quota_exhausted_pauses(monkeypatch):
    _with_names(monkeypatch)
    seen: list = []
    search = _api(seen, status=429)

    async def go():
        await search.search(None, "t", "unfair dismissal remedies", 5)
        await search.search(None, "t", "eviction without notice", 5)

    asyncio.run(go())
    assert len(seen) == 1
