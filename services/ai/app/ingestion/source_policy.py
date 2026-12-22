"""Which public-law sources automated ingestion may fetch from.

Kenya Law (kenyalaw.org) publishes, in its robots.txt, the content signal
``ai-input=no, ai-train=no`` and disallows the judgment, gazette and AKN
provision paths for crawlers. Its pages also sit behind a bot challenge. Its own
guidance points API and bulk users to the Laws.Africa platform. So this service
never fetches it automatically: not the crawlers, not the auto-updater.

The check sits in the HTTP transport, so every request made by an ingestion
client goes through it, whichever crawler builds the URL. Lawful routes for the
same law (a licensed AKN feed, official PDFs a firm uploads) don't use these
hosts.
"""
from __future__ import annotations

import httpx

# Hosts whose published terms forbid automated use of their pages as AI input.
BLOCKED_HOSTS = frozenset({"kenyalaw.org", "new.kenyalaw.org", "www.kenyalaw.org"})


class SourcePolicyError(PermissionError):
    pass


def is_blocked(url: str) -> bool:
    host = (httpx.URL(url).host or "").lower().rstrip(".")
    return any(host == h or host.endswith("." + h) for h in BLOCKED_HOSTS)


class PolicyTransport(httpx.AsyncBaseTransport):
    """Refuses requests to blocked hosts before anything is sent."""

    def __init__(self, inner: httpx.AsyncBaseTransport | None = None) -> None:
        self._inner = inner or httpx.AsyncHTTPTransport(retries=1)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if is_blocked(str(request.url)):
            raise SourcePolicyError(
                f"{request.url.host}: its published terms (robots.txt content signal "
                "ai-input=no) forbid automated fetching for AI use; use a licensed source")
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def ingestion_client(user_agent: str) -> httpx.AsyncClient:
    """The only HTTP client ingestion code should build."""
    return httpx.AsyncClient(headers={"User-Agent": user_agent}, transport=PolicyTransport(),
                             timeout=30, follow_redirects=True)
