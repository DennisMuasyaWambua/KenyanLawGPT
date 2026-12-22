"""Automated ingestion never fetches hosts whose terms forbid AI use."""
import httpx
import pytest

from app.ingestion.source_policy import (
    PolicyTransport, SourcePolicyError, ingestion_client, is_blocked)


@pytest.mark.parametrize("url,blocked", [
    ("https://new.kenyalaw.org/akn/ke/act/2010/constitution", True),
    ("http://kenyalaw.org/caselaw/", True),
    ("https://www.kenyalaw.org/", True),
    ("https://NEW.KenyaLaw.org./judgments/", True),
    ("https://api.laws.africa/v3/works", False),
    ("https://notkenyalaw.org/", False),
    ("https://kenyalaw.org.example.com/", False),
])
def test_is_blocked(url, blocked):
    assert is_blocked(url) is blocked


class Recorder(httpx.AsyncBaseTransport):
    def __init__(self):
        self.seen = []

    async def handle_async_request(self, request):
        self.seen.append(str(request.url))
        if request.url.host == "example.org":
            return httpx.Response(302, headers={"location": "https://new.kenyalaw.org/judgments/"})
        return httpx.Response(200, text="ok")


@pytest.mark.asyncio
async def test_transport_refuses_before_sending_including_after_a_redirect():
    inner = Recorder()
    async with httpx.AsyncClient(transport=PolicyTransport(inner), follow_redirects=True) as c:
        with pytest.raises(SourcePolicyError):
            await c.get("https://new.kenyalaw.org/akn/ke/act/2010/constitution")
        assert inner.seen == []                          # nothing left the box
        assert (await c.get("https://api.laws.africa/v3/")).text == "ok"
        with pytest.raises(SourcePolicyError):
            await c.get("https://example.org/")          # redirects into a blocked host
    assert "kenyalaw" not in " ".join(inner.seen)


@pytest.mark.asyncio
async def test_ingestion_client_uses_the_policy():
    async with ingestion_client("test/1.0") as c:
        with pytest.raises(SourcePolicyError):
            await c.get("https://kenyalaw.org/")
