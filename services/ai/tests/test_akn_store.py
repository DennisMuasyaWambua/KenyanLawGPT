"""AKN -> public corpus tables, against a live Postgres (integration)."""
import asyncio
import os

import pytest

from tests.test_akn import CONSTITUTION

pytestmark = pytest.mark.skipif(os.environ.get("WAKILI_INTEGRATION") != "1",
                                reason="integration suite: needs Postgres")


def test_load_lookup_and_reload():
    from app import db as dbx
    from app.akn.citations import extract
    from app.akn.parser import parse_akn
    from app.akn.store import doc_id_for, lookup_citation, provision_texts, upsert_akn
    from app.config import load
    from app.embeddings import HashingEmbedder

    async def scenario():
        pool = await dbx.init_pool(load().database_url)
        emb = HashingEmbedder(1024)
        doc = parse_akn(CONSTITUTION)
        try:
            async with pool.acquire() as conn:
                await conn.execute("DELETE FROM public_documents WHERE doc_id = $1", doc_id_for(doc.work_uri))
                first = await upsert_akn(conn, doc, emb)
                again = await upsert_akn(conn, doc, emb)
                [q] = extract("What does Article 47 say?")
                hits = await lookup_citation(conn, q.key)
                edges = await conn.fetch("SELECT rel_type, dst_work_uri, dst_e_id, method "
                                         "FROM public_legal_edges WHERE src_doc_id = $1", first["doc_id"])
                tsv = await conn.fetchval(
                    "SELECT count(*) FROM public_provisions WHERE doc_id = $1 "
                    "AND search_tsv @@ plainto_tsquery('english', 'procedurally fair')", first["doc_id"])
                newer = parse_akn(CONSTITUTION.replace(b"2010-09-03", b"2024-01-01")
                                  .replace(b"expeditious", b"prompt"))
                updated = await upsert_akn(conn, newer, emb)
                count = await conn.fetchval("SELECT count(*) FROM public_provisions WHERE doc_id = $1",
                                            first["doc_id"])
                return first, again, hits, edges, tsv, updated, count, provision_texts(doc)
        finally:
            await pool.close()

    first, again, hits, edges, tsv, updated, count, texts = asyncio.run(scenario())
    assert first["status"] == "new" and first["doc_id"] == "akn-ke-act-2010-constitution"
    assert again["status"] == "unchanged"
    assert hits and hits[0]["e_id"] == "chp_4__part_2__art_47" and hits[0]["num"] == "47"
    assert [(e["rel_type"], e["dst_work_uri"], e["dst_e_id"], e["method"]) for e in edges] == [
        ("CITES", "/akn/ke/act/2015/4", "sec_7", "akn_link")]
    assert tsv == 1
    assert updated["status"] == "updated" and count == 6          # replaced, not duplicated
    assert texts[3].startswith("Constitution of Kenya > Chapter 4 The Bill of Rights > Part 2")
