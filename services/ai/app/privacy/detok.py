"""Put real values back into text leaving the AI service for a firm's own users.

Chunks are stored and sent to models redacted, so answers and source snippets
carry tokens like ``[[PERSON_3f9a1c0b2d4e]]``. Every chunk a response draws on
already passed the document access check for this viewer, so the values recorded
for those chunks, and no others, may be restored on the way out: a token typed
into a question or suggested to the model stays a token. Restoration happens only
here, at the gRPC exit, never before a model call.
"""
from __future__ import annotations

from typing import AsyncIterator, Optional

from .. import db as dbx
from . import vault
from .redaction import TOKEN_RE

_MAX_TOKEN_LEN = 40      # "[[" + type + "_" + 12 hex + "]]", with headroom


class Detokenizer:
    def __init__(self, pool, master_key: Optional[bytes], tenant_id: str) -> None:
        self.pool = pool
        self.tenant_id = tenant_id
        self.keys = vault.firm_keys(master_key, tenant_id) if master_key else None
        self._cache: dict[str, str] = {}
        self._allowed: set[str] = set()

    async def permit(self, chunks) -> "Detokenizer":
        """Allow the tokens recorded for the firm chunks this response draws on."""
        ids = [int(c.chunk_id) for c in chunks
               if c.source_type == "TENANT_PRIVATE" and c.chunk_id.isdigit()]
        if ids and self.keys is not None:
            async with dbx.tenant_tx(self.pool, self.tenant_id) as conn:
                rows = await conn.fetch(
                    "SELECT token FROM pii_occurrences WHERE chunk_id = ANY($1::bigint[])", ids)
            self._allowed.update(r["token"] for r in rows)
        return self

    async def _resolve(self, tokens: set[str]) -> None:
        missing = sorted(t for t in tokens & self._allowed if t not in self._cache)
        if not missing or self.keys is None:
            return
        async with dbx.tenant_tx(self.pool, self.tenant_id) as conn:
            rows = await conn.fetch(
                "SELECT token, value_cipher FROM pii_vault WHERE token = ANY($1::text[])", missing)
        for r in rows:
            self._cache[r["token"]] = vault.unseal(self.keys, r["token"], bytes(r["value_cipher"]))
        for t in missing:
            self._cache.setdefault(t, t)          # unknown tokens stay as they are

    async def text(self, s: str) -> str:
        if not s or "[[" not in s or self.keys is None:
            return s
        await self._resolve({m.group(0) for m in TOKEN_RE.finditer(s)})
        return TOKEN_RE.sub(lambda m: self._cache.get(m.group(0), m.group(0)), s)

    async def stream(self, pieces: AsyncIterator[str]) -> AsyncIterator[str]:
        """Streamed variant: holds back a possible token cut between two pieces."""
        buf = ""
        async for piece in pieces:
            buf += piece
            cut = buf.rfind("[[")
            if cut != -1 and "]]" not in buf[cut:] and len(buf) - cut < _MAX_TOKEN_LEN:
                ready, buf = buf[:cut], buf[cut:]
            else:
                ready, buf = buf, ""
            if ready:
                yield await self.text(ready)
        if buf:
            yield await self.text(buf)
