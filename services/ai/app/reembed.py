"""Re-embed vectors made by a different model from the one now configured.

Run after changing the embedding model (for example adding VOYAGE_API_KEY):

    python -m app.reembed
"""
from __future__ import annotations

import asyncio
from typing import Optional

import asyncpg

from . import db as dbx
from .config import load
from .embeddings import EmbeddingProvider, make_embedder

BATCH = 128


async def reembed_rows(conn: asyncpg.Connection, embedder: EmbeddingProvider, table: str,
                       doc_id: Optional[str] = None) -> int:
    """``table`` is a fixed internal name, never user input."""
    column = "doc_id" if table.endswith("public_vectors") else "archive_id::text"
    total = 0
    while True:
        rows = await conn.fetch(
            f"""SELECT id, chunk_text FROM {table}
                WHERE embedding_model <> $1 AND ($2::text IS NULL OR {column} = $2)
                ORDER BY id LIMIT {BATCH}""",
            embedder.name, doc_id)
        if not rows:
            return total
        vectors = await embedder.embed([r["chunk_text"] for r in rows])
        await conn.executemany(
            f"UPDATE {table} SET embedding = $2::vector, embedding_model = $3 WHERE id = $1",
            [(r["id"], dbx.vec_literal(v), embedder.name) for r, v in zip(rows, vectors)])
        total += len(rows)


async def _tenant_ids(pool: asyncpg.Pool) -> list[str]:
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT id::text AS id FROM public.tenants WHERE status <> 'deleted'")
    return [r["id"] for r in rows]


async def stale_vector_count(pool: asyncpg.Pool, model: str) -> int:
    async with pool.acquire() as conn:
        total = await conn.fetchval(
            "SELECT count(*) FROM public.public_vectors WHERE embedding_model <> $1", model)
    for tenant_id in await _tenant_ids(pool):
        async with dbx.tenant_tx(pool, tenant_id) as conn:
            total += await conn.fetchval(
                "SELECT count(*) FROM archive_chunks WHERE embedding_model <> $1", model)
    return total


async def reembed_all(pool: asyncpg.Pool, embedder: EmbeddingProvider) -> int:
    async with pool.acquire() as conn:
        total = await reembed_rows(conn, embedder, "public.public_vectors")
    for tenant_id in await _tenant_ids(pool):
        async with dbx.tenant_tx(pool, tenant_id) as conn:
            total += await reembed_rows(conn, embedder, "archive_chunks")
    return total


async def main() -> None:
    cfg = load()
    pool = await dbx.init_pool(cfg.database_url)
    try:
        embedder = make_embedder(cfg)
        print(f"re-embedded {await reembed_all(pool, embedder)} chunk(s) with {embedder.name}")
    finally:
        await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
