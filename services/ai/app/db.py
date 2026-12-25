"""Postgres access: shared public corpus tables + per-tenant schema vectors.

Tenant isolation invariants:
  * every tenant-scoped statement runs inside a transaction whose
    search_path is pinned via ``tenant_tx`` from a *validated* tenant id;
  * the public corpus lives in explicit ``public.``-qualified tables.
"""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import date
from typing import Any, AsyncIterator, Optional, Sequence

import asyncpg

from .tenancy import Viewer, schema_for, viewer_var

# Treatments after which a public document is still law. An amended Act and a
# distinguished case remain in force; repealed, overturned and superseded do not.
IN_FORCE_STATUSES = ("current", "amended", "distinguished")
_IN_FORCE_SQL = "d.status IN (" + ", ".join(f"'{s}'" for s in IN_FORCE_STATUSES) + ")"


def _access_sql(user_param: int, all_param: int, d: str = "d") -> str:
    """Who may use a firm document; the same rule as the gateway's
    repository.DocVisibleSQL. The Managing Partner, the uploader and people it is
    shared with always; otherwise an unrestricted document on no matter (firm
    precedents) is firm-wide, and one on a matter only for that matter's team."""
    u, a = f"${user_param}::uuid", f"${all_param}::boolean"
    return f"""({a} OR {d}.uploaded_by = {u}
              OR EXISTS (SELECT 1 FROM archive_shares s WHERE s.archive_id = {d}.id AND s.user_id = {u})
              OR ({d}.restricted = false AND ({d}.file_id IS NULL OR EXISTS (
                    SELECT 1 FROM matter_members mm WHERE mm.file_id = {d}.file_id
                       AND mm.user_id = {u} AND mm.revoked_at IS NULL))))"""


def _visible_sql(user_param: int, all_param: int) -> str:
    """The firm documents a viewer may use: never a replaced version, and only
    those _access_sql allows."""
    return f"d.superseded = false AND {_access_sql(user_param, all_param)}"


def _any_word_tsquery(param: int) -> str:
    """A tsquery matching ANY meaningful word of the question. Requiring all of
    them (websearch_to_tsquery) left ordinary questions with no hits at all."""
    return f"CAST(replace(plainto_tsquery('english', ${param})::text, '&', '|') AS tsquery)"


_KEYWORD_CANDIDATES = 200


def _keyword_search_sql(select: str, source: str) -> str:
    """Any-word search over the stored search_tsv column, ranked in two steps to
    stay fast: take the best candidates by ts_rank, then put first those that
    contain more distinct words of the question, closer together (ts_rank_cd).
    $1 = question, $2 = limit."""
    return f"""
        WITH candidates AS MATERIALIZED (
            SELECT {select}, search_tsv, q AS terms, ts_rank(search_tsv, q, 1) AS score
            {source} AND search_tsv @@ q
            ORDER BY score DESC
            LIMIT {_KEYWORD_CANDIDATES})
        SELECT * FROM candidates c
        ORDER BY (SELECT count(*) FROM unnest(tsvector_to_array(to_tsvector('english', $1))) word
                  WHERE c.search_tsv @@ CAST(quote_literal(word) AS tsquery)) DESC,
                 ts_rank_cd(c.search_tsv, c.terms) DESC, score DESC
        LIMIT $2"""


async def hidden_archive_ids(conn: asyncpg.Connection, ids: Sequence[str]) -> set[str]:
    """Which of these ids are firm documents the current viewer may not use."""
    viewer: Viewer = viewer_var.get()
    rows = await conn.fetch(
        f"""SELECT d.id::text AS id FROM archives d
            WHERE d.id::text = ANY($1::text[]) AND ({_visible_sql(2, 3)}) IS NOT TRUE""",
        list(ids), viewer.user_id, viewer.sees_all,
    )
    return {r["id"] for r in rows}


async def restricted_archive_ids(conn: asyncpg.Connection, ids: Sequence[str]) -> set[str]:
    """Which of these ids the current viewer may not use (restricted, or on a
    matter whose team they are not on). Unlike hidden_archive_ids, an older
    version of a document they may see does not count."""
    viewer: Viewer = viewer_var.get()
    rows = await conn.fetch(
        f"""SELECT d.id::text AS id FROM archives d
           WHERE d.id::text = ANY($1::text[]) AND {_access_sql(2, 3)} IS NOT TRUE""",
        list(ids), viewer.user_id, viewer.sees_all,
    )
    return {r["id"] for r in rows}


def _as_date(value):
    """Accept an ISO 'YYYY-MM-DD' string or a date; return a date for a date
    query param (asyncpg won't coerce a str into a date column)."""
    if value is None or isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


async def init_pool(dsn: str) -> asyncpg.Pool:
    return await asyncpg.create_pool(dsn, min_size=2, max_size=10)


def vec_literal(vec: Sequence[float]) -> str:
    """pgvector text representation; bound as a parameter and cast ::vector."""
    return "[" + ",".join(f"{x:.6f}" for x in vec) + "]"


@asynccontextmanager
async def tenant_tx(pool: asyncpg.Pool, tenant_id: str) -> AsyncIterator[asyncpg.Connection]:
    """Transaction pinned to the tenant's schema (plus public for the vector
    type). SET LOCAL scopes the search_path to this transaction only, so
    pooled connections cannot leak tenant state."""
    schema = schema_for(tenant_id)  # raises on anything malformed
    async with pool.acquire() as conn:
        async with conn.transaction():
            # schema passed regex ^tenant_[0-9a-f]{32}$ — safe to interpolate.
            await conn.execute(f'SET LOCAL search_path = "{schema}", public')
            yield conn


# --- tenant-private vectors ---

async def insert_chunks(
    conn: asyncpg.Connection,
    archive_id: str,
    chunks: Sequence[str],
    embeddings: Sequence[Sequence[float]],
    metadata: Optional[dict] = None,
    embedding_model: str = "",
) -> int:
    meta = json.dumps(metadata or {})
    rows = [
        (archive_id, i, chunk, vec_literal(emb), meta, embedding_model)
        for i, (chunk, emb) in enumerate(zip(chunks, embeddings))
    ]
    await conn.executemany(
        """INSERT INTO archive_chunks (archive_id, chunk_index, chunk_text, embedding, metadata,
                                       embedding_model)
           VALUES ($1, $2, $3, $4::vector, $5::jsonb, $6)""",
        rows,
    )
    return len(rows)


async def insert_redacted_chunks(
    conn: asyncpg.Connection,
    archive_id: str,
    chunks: Sequence[str],
    embeddings: Sequence[Sequence[float]],
    metadata: Optional[dict] = None,
    embedding_model: str = "",
    redaction_version: int = 1,
) -> list[int]:
    """Like insert_chunks, for text already redacted; returns the new chunk ids so
    the PII vault can record which chunk holds which token."""
    meta = json.dumps(metadata or {})
    ids: list[int] = []
    for i, (chunk, emb) in enumerate(zip(chunks, embeddings)):
        ids.append(await conn.fetchval(
            """INSERT INTO archive_chunks (archive_id, chunk_index, chunk_text, embedding, metadata,
                                           embedding_model, redaction_version)
               VALUES ($1, $2, $3, $4::vector, $5::jsonb, $6, $7) RETURNING id""",
            archive_id, i, chunk, vec_literal(emb), meta, embedding_model, redaction_version))
    return ids


async def known_names_for_archive(conn: asyncpg.Connection, archive_id: str) -> list[tuple[str, bool]]:
    """(name, is_minor) for the people a document's matter already records: its
    parties and its client. These are redacted wherever they appear."""
    rows = await conn.fetch(
        """SELECT mp.display_name AS name, mp.is_minor
             FROM archives a JOIN matter_parties mp ON mp.file_id = a.file_id
            WHERE a.id = $1
           UNION
           SELECT c.name, false
             FROM archives a JOIN files f ON f.id = a.file_id JOIN clients c ON c.id = f.client_id
            WHERE a.id = $1""", archive_id)
    return [(r["name"], r["is_minor"]) for r in rows if (r["name"] or "").strip()]


async def firm_names(conn: asyncpg.Connection, tenant_id: str) -> list[str]:
    """Every name the firm records, to keep out of anything sent outside."""
    rows = await conn.fetch(
        """SELECT name FROM clients
           UNION SELECT display_name FROM matter_parties
           UNION SELECT full_name FROM users
           UNION SELECT name FROM public.tenants WHERE id = $1::uuid""", tenant_id)
    return [r["name"] for r in rows if (r["name"] or "").strip()]


async def record_pages(conn: asyncpg.Connection, archive_id: str, pages: Sequence[Any],
                       ocr_status: str, ocr_confidence: Optional[float]) -> None:
    """Per-page extraction method and OCR confidence, plus the document summary."""
    await conn.execute("DELETE FROM archive_pages WHERE archive_id = $1", archive_id)
    await conn.executemany(
        """INSERT INTO archive_pages (archive_id, page_no, extraction, ocr_confidence, needs_review)
           VALUES ($1, $2, $3, $4, $5)""",
        [(archive_id, p.page_no, p.extraction, p.ocr_confidence, p.needs_review) for p in pages])
    await conn.execute("UPDATE archives SET ocr_status = $2, ocr_confidence = $3 WHERE id = $1",
                       archive_id, ocr_status, ocr_confidence)


async def set_redaction_status(conn: asyncpg.Connection, archive_id: str, status: str) -> None:
    await conn.execute("UPDATE archives SET redaction_status = $2 WHERE id = $1", archive_id, status)


async def delete_chunks(conn: asyncpg.Connection, archive_ids: Sequence[str]) -> int:
    if not archive_ids:
        return 0
    result = await conn.execute(
        "DELETE FROM archive_chunks WHERE archive_id = ANY($1::uuid[])", list(archive_ids)
    )
    return int(result.split()[-1])


def _file_scope_sql(param: int) -> str:
    """With a file id, only that file's documents and ones attached to no file.
    With '' only unattached ones. With NULL, no restriction."""
    return (f"(${param}::text IS NULL OR d.file_id IS NULL "
            f"OR d.file_id::text = ${param}::text)")


async def search_tenant_chunks(
    conn: asyncpg.Connection, query_vec: Sequence[float], top_k: int,
    file_scope: Optional[str] = None,
) -> list[dict[str, Any]]:
    viewer = viewer_var.get()
    # The access filter runs during the index scan; without this a narrow set of
    # matters can get back fewer rows than it has.
    await conn.execute("SET LOCAL hnsw.iterative_scan = strict_order")
    rows = await conn.fetch(
        f"""SELECT c.id::text AS chunk_id, c.archive_id::text AS archive_id, c.chunk_text,
                  c.metadata::text AS metadata,
                  1 - (c.embedding <=> $1::vector) AS score,
                  d.filename, d.doc_kind
           FROM archive_chunks c
           JOIN archives d ON d.id = c.archive_id
           WHERE c.embedding IS NOT NULL
             AND {_visible_sql(3, 4)}
             AND {_file_scope_sql(5)}
           ORDER BY c.embedding <=> $1::vector
           LIMIT $2""",
        vec_literal(query_vec), top_k, viewer.user_id, viewer.sees_all, file_scope,
    )
    return [dict(r) for r in rows]


async def search_tenant_chunks_lexical(
    conn: asyncpg.Connection, query: str, top_k: int, file_scope: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Full-text counterpart of search_tenant_chunks (same row shape)."""
    viewer = viewer_var.get()
    rows = await conn.fetch(
        _keyword_search_sql(
            """c.id::text AS chunk_id, c.archive_id::text AS archive_id, c.chunk_text,
               c.metadata::text AS metadata, d.filename, d.doc_kind""",
            f"""FROM archive_chunks c
                JOIN archives d ON d.id = c.archive_id,
                     {_any_word_tsquery(1)} AS q
                WHERE {_visible_sql(3, 4)} AND {_file_scope_sql(5)}"""),
        query, top_k, viewer.user_id, viewer.sees_all, file_scope,
    )
    return [dict(r) for r in rows]


# --- shared public corpus ---

async def search_public_chunks(
    pool: asyncpg.Pool, query_vec: Sequence[float], top_k: int, include_superseded: bool,
    as_of: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Vector search over the public corpus. When ``as_of`` (ISO date) is given,
    return the version of each instrument that was IN FORCE on that date —
    effective on/before it and not yet repealed — so historical questions
    ('what did the law say in 2019') see period-accurate law, not today's."""
    async with pool.acquire() as conn:
        if as_of:
            rows = await conn.fetch(
                """SELECT v.id::text AS chunk_id, v.doc_id, v.chunk_text, v.metadata::text AS metadata,
                          1 - (v.embedding <=> $1::vector) AS score,
                          d.title, d.doc_type, d.source_url, d.court, d.citation, d.year, d.status,
                          d.akn_work_uri, d.expression_date
                   FROM public.public_vectors v
                   JOIN public.public_documents d ON d.doc_id = v.doc_id
                   WHERE (d.effective_date IS NULL OR d.effective_date <= $3::date)
                     AND (d.repealed_date IS NULL OR d.repealed_date > $3::date)
                   ORDER BY v.embedding <=> $1::vector
                   LIMIT $2""",
                vec_literal(query_vec), top_k, _as_date(as_of),
            )
        else:
            rows = await conn.fetch(
                """SELECT v.id::text AS chunk_id, v.doc_id, v.chunk_text, v.metadata::text AS metadata,
                          1 - (v.embedding <=> $1::vector) AS score,
                          d.title, d.doc_type, d.source_url, d.court, d.citation, d.year, d.status,
                          d.akn_work_uri, d.expression_date
                   FROM public.public_vectors v
                   JOIN public.public_documents d ON d.doc_id = v.doc_id
                   WHERE ($3 OR """ + _IN_FORCE_SQL + """)
                   ORDER BY v.embedding <=> $1::vector
                   LIMIT $2""",
                vec_literal(query_vec), top_k, include_superseded,
            )
    return [dict(r) for r in rows]

async def search_public_chunks_lexical(
    pool: asyncpg.Pool, query: str, top_k: int, include_superseded: bool,
    as_of: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Full-text counterpart of search_public_chunks (same row shape and the
    same status / as_of filters)."""
    cols = """v.id::text AS chunk_id, v.doc_id, v.chunk_text, v.metadata::text AS metadata,
              d.title, d.doc_type, d.source_url, d.court, d.citation, d.year, d.status,
              d.akn_work_uri, d.expression_date"""
    base = f"""FROM public.public_vectors v
               JOIN public.public_documents d ON d.doc_id = v.doc_id,
                    {_any_word_tsquery(1)} AS q"""
    async with pool.acquire() as conn:
        if as_of:
            rows = await conn.fetch(
                _keyword_search_sql(cols, f"""{base}
                    WHERE (d.effective_date IS NULL OR d.effective_date <= $3::date)
                      AND (d.repealed_date IS NULL OR d.repealed_date > $3::date)"""),
                query, top_k, _as_date(as_of))
        else:
            rows = await conn.fetch(
                _keyword_search_sql(cols, f"{base} WHERE ($3 OR {_IN_FORCE_SQL})"),
                query, top_k, include_superseded)
    return [dict(r) for r in rows]


async def docs_in_force_as_of(pool: asyncpg.Pool, as_of: str) -> list[dict[str, Any]]:
    """Metadata-only helper: which public documents were in force on ``as_of``."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT doc_id, title, status, version, effective_date, repealed_date
               FROM public.public_documents
               WHERE (effective_date IS NULL OR effective_date <= $1::date)
                 AND (repealed_date IS NULL OR repealed_date > $1::date)
               ORDER BY doc_id""",
            _as_date(as_of),
        )
    return [dict(r) for r in rows]


async def get_watermark(pool: asyncpg.Pool, source_type: str):
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT last_ingested_at FROM public.ingestion_watermark WHERE source_type = $1",
            source_type,
        )


async def set_watermark(pool: asyncpg.Pool, source_type: str, ts) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO public.ingestion_watermark (source_type, last_ingested_at)
               VALUES ($1, $2)
               ON CONFLICT (source_type) DO UPDATE SET last_ingested_at = EXCLUDED.last_ingested_at""",
            source_type, ts,
        )


async def get_public_document(pool: asyncpg.Pool, doc_id: str) -> Optional[dict[str, Any]]:
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM public.public_documents WHERE doc_id = $1", doc_id)
    return dict(row) if row else None


async def public_doc_text(pool: asyncpg.Pool, doc_id: str, max_chunks: int = 6) -> str:
    """Concatenate a public document's leading chunks (for judge-profile outcome
    classification). Public data only — no tenant scope involved."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT chunk_text FROM public.public_vectors
               WHERE doc_id = $1 ORDER BY id LIMIT $2""",
            doc_id, max_chunks,
        )
    return "\n".join(r["chunk_text"] for r in rows)


async def find_public_docs_by_title(pool: asyncpg.Pool, needle: str, limit: int = 3) -> list[dict[str, Any]]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"""SELECT doc_id, title, doc_type, citation, source_url, court, year, status
               FROM public.public_documents d
               WHERE title ILIKE '%' || $1 || '%' AND {_IN_FORCE_SQL} LIMIT $2""",
            needle, limit,
        )
    return [dict(r) for r in rows]
