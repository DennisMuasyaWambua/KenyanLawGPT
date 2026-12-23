"""Redact firm chunks that were indexed before redaction existed.

    python -m app.privacy.reprocess

Chunks with redaction_version = 0 hold the original text. Each is redacted in
place (the same deterministic tokens new ingestion uses), its values go into the
firm's vault, it is re-embedded from the redacted text, and its version becomes
1. Nothing is fetched or re-transcribed, so audio is not sent to a speech API
again. Safe to re-run: done chunks are skipped.
"""
from __future__ import annotations

import asyncio

from .. import db as dbx
from ..config import load
from ..embeddings import EmbeddingProvider, make_embedder
from ..reembed import _tenant_ids
from . import vault
from .ner import make_name_detector
from .redaction import KnownName, redact

BATCH = 64


async def redact_legacy_chunks(conn, keys: vault.FirmKeys, embedder: EmbeddingProvider,
                               ner=None) -> int:
    """One firm, inside its tenant_tx. Returns the number of chunks redacted."""
    names_by_archive: dict[str, list[KnownName]] = {}
    total = 0
    while True:
        rows = await conn.fetch(
            f"""SELECT id, archive_id::text AS archive_id, chunk_text FROM archive_chunks
                 WHERE redaction_version = 0 ORDER BY id LIMIT {BATCH}""")
        if not rows:
            return total
        redacted: list[str] = []
        for r in rows:
            if r["archive_id"] not in names_by_archive:
                names_by_archive[r["archive_id"]] = [
                    KnownName(n, "minor" if minor else "person")
                    for n, minor in await dbx.known_names_for_archive(conn, r["archive_id"])]
            detected = await asyncio.to_thread(ner.find, r["chunk_text"]) if ner else []
            result = redact(r["chunk_text"], keys.token_hmac, names_by_archive[r["archive_id"]], detected)
            await vault.store(conn, keys, result.redactions)
            redacted.append(result.text)
        vectors = await embedder.embed(redacted)
        for r, text, vec in zip(rows, redacted, vectors):
            await conn.execute(
                """UPDATE archive_chunks SET chunk_text = $2, embedding = $3::vector,
                          embedding_model = $4, redaction_version = 1 WHERE id = $1""",
                r["id"], text, dbx.vec_literal(vec), embedder.name)
            await vault.record_occurrences(conn, r["id"], text)
        await conn.execute(
            """UPDATE archives a SET redaction_status = 'done'
                WHERE a.id = ANY($1::uuid[]) AND NOT EXISTS (
                      SELECT 1 FROM archive_chunks c WHERE c.archive_id = a.id AND c.redaction_version = 0)""",
            list({r["archive_id"] for r in rows}))
        total += len(rows)


async def main() -> None:
    cfg = load()
    if not cfg.pii_vault_key:
        raise SystemExit("PII_VAULT_KEY is not set")
    master = vault.load_master_key(cfg.pii_vault_key)
    embedder = make_embedder(cfg)
    ner = make_name_detector(cfg)
    if ner is None:
        print("warning: no name-detection model; only recorded parties and patterned "
              "identifiers will be redacted (scripts/prepare_ner.py)")
    pool = await dbx.init_pool(cfg.database_url)
    try:
        for tenant_id in await _tenant_ids(pool):
            async with dbx.tenant_tx(pool, tenant_id) as conn:
                n = await redact_legacy_chunks(conn, vault.firm_keys(master, tenant_id), embedder, ner)
            print(f"{tenant_id}: redacted {n} chunk(s) with {embedder.name}")
    finally:
        await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
