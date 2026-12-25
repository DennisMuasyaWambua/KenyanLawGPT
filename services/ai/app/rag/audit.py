"""Retrieval audit: which chunks went into which prompt, for whom, under which
access filter. Append-only in the firm's own schema; ids and a hash of the
question, never document text or the question itself."""
from __future__ import annotations

import hashlib
import json
import uuid
from typing import Optional

from .. import db as dbx
from ..logging_setup import log, trace_id_var
from ..tenancy import viewer_var

_LOCAL_PROVIDERS = ("OllamaProvider", "MockProvider")


def leaves_server(llm) -> bool:
    """Whether a prompt may reach a hosted model: any provider it can fall back to counts."""
    members = [getattr(llm, a, None) for a in ("_primary", "_secondary")]
    if any(members):
        return any(leaves_server(m) for m in members if m is not None)
    return type(llm).__name__ not in _LOCAL_PROVIDERS


def _uuid_or_none(value: Optional[str]) -> Optional[str]:
    try:
        return str(uuid.UUID(value)) if value else None
    except ValueError:
        return None


async def record(pool, tenant_id: str, feature: str, query: str, chunks: list, llm,
                 file_scope: Optional[str] = None) -> None:
    """Raises if the record cannot be written: no prompt goes out unrecorded."""
    viewer = viewer_var.get()
    if not viewer.user_id:
        log().warning("retrieval not audited: the request names no user")
        return
    private = [c for c in chunks if c.source_type == "TENANT_PRIVATE"]
    public = [{"doc_id": c.source_id, "e_id": c.metadata.get("e_id", "")}
              for c in chunks if c.source_type == "PUBLIC"]
    async with dbx.tenant_tx(pool, tenant_id) as conn:
        allowed = await conn.fetch(
            """SELECT id AS file_id FROM files WHERE $2
               UNION SELECT file_id FROM matter_members
                      WHERE user_id = $1::uuid AND revoked_at IS NULL""",
            viewer.user_id, viewer.sees_all)
        files = {}
        if private:
            files = {r["id"]: r["file_id"] for r in await conn.fetch(
                """SELECT id::text AS id, file_id::text AS file_id FROM archives
                    WHERE id::text = ANY($1::text[])""", [c.source_id for c in private])}
        await conn.execute(
            """INSERT INTO retrieval_events
                 (id, trace_id, user_id, feature, file_scope, authorized_file_ids, query_sha256,
                  private_chunks, public_refs, llm_provider, left_server)
               VALUES ($1,$2,$3,$4,$5,$6,$7,$8::jsonb,$9::jsonb,$10,$11)""",
            str(uuid.uuid4()), trace_id_var.get() or "", viewer.user_id, feature,
            _uuid_or_none(file_scope), [r["file_id"] for r in allowed],
            hashlib.sha256(query.encode()).hexdigest(),
            json.dumps([{"archive_id": c.source_id, "chunk_id": c.chunk_id,
                         "file_id": files.get(c.source_id)} for c in private]),
            json.dumps(public), type(llm).__name__, leaves_server(llm))
