"""Copy the public law held in Postgres into Neo4j, which Stage 2 traverses.

    python -m app.rag.graph_sync

Postgres is the record: the graph holds identifiers, headings and relationships,
never provision text or anything belonging to a firm, and can be rebuilt at any
time. Documents already in the graph with the same content are left alone.
"""
from __future__ import annotations

import asyncio

from ..logging_setup import log

_LABELS = {"constitution": "Constitution", "act": "Act", "bill": "Bill",
           "judgment": "Judgment", "officialGazette": "Gazette"}
_EDGE_TYPES = ("CITES", "AMENDS", "REPEALS", "SUPERSEDES", "ENACTED_UNDER",
               "INTERPRETS", "OVERTURNS", "DISTINGUISHES", "FOLLOWS")

_SCHEMA = (
    "CREATE CONSTRAINT legal_document_akn_uri IF NOT EXISTS "
    "FOR (d:LegalDocument) REQUIRE d.akn_uri IS UNIQUE",
    "CREATE CONSTRAINT provision_identity IF NOT EXISTS "
    "FOR (p:Provision) REQUIRE (p.akn_uri, p.eId) IS UNIQUE",
    "CREATE INDEX provision_key IF NOT EXISTS FOR (p:Provision) ON (p.key)",
    "CREATE INDEX legal_document_doc_id IF NOT EXISTS FOR (d:LegalDocument) ON (d.doc_id)",
)


def provision_key(akn_uri: str, e_id: str) -> str:
    return f"{akn_uri}#{e_id}"


async def sync(pool, graph) -> dict:
    for stmt in _SCHEMA:
        await graph._run_internal(stmt, {})
    async with pool.acquire() as conn:
        docs = await conn.fetch(
            """SELECT doc_id, title, doc_type, akn_work_uri AS uri, expression_date, canonical_url,
                      status, content_hash, metadata->>'akn_subtype' AS subtype
                 FROM public.public_documents
                WHERE akn_work_uri IS NOT NULL AND source_format <> 'sample'""")
    async with graph._driver.session() as session:
        have = {r["uri"]: r["stamp"] async for r in await session.run(
            "MATCH (d:Public:LegalDocument) RETURN d.akn_uri AS uri, d.stamp AS stamp")}

    loaded = 0
    for d in docs:
        stamp = f"{d['content_hash']}:{d['status']}:{d['expression_date']}"
        if have.get(d["uri"]) == stamp:
            continue
        async with pool.acquire() as conn:
            provisions = [dict(p) for p in await conn.fetch(
                """SELECT e_id, parent_e_id, kind, num, heading FROM public.public_provisions
                    WHERE doc_id = $1 ORDER BY ordinal""", d["doc_id"])]
        for p in provisions:
            p["key"] = provision_key(d["uri"], p["e_id"])
            p["parent_key"] = provision_key(d["uri"], p["parent_e_id"]) if p["parent_e_id"] else None
        await _replace_document(graph, d, stamp, provisions)
        loaded += 1

    async with graph._driver.session() as session:
        await session.run("""MATCH (d:Public:LegalDocument) WHERE NOT d.akn_uri IN $uris
                             OPTIONAL MATCH (p:Public:Provision {akn_uri: d.akn_uri})
                             DETACH DELETE d, p""", uris=[d["uri"] for d in docs])
    edges = await _write_edges(pool, graph)
    return {"documents": len(docs), "updated": loaded, "edges": edges}


async def _replace_document(graph, d, stamp: str, provisions: list[dict]) -> None:
    label = _LABELS.get(d["subtype"] or "") or ("Constitution" if d["doc_type"] == "constitution"
                                                else "Act")
    doc = {"akn_uri": d["uri"], "doc_id": d["doc_id"], "title": d["title"],
           "doc_type": d["doc_type"], "status": d["status"], "canonical_url": d["canonical_url"],
           "expression_date": str(d["expression_date"] or ""), "stamp": stamp, "is_public": True}

    async def work(tx):
        await tx.run("MATCH (p:Public:Provision {akn_uri: $uri}) DETACH DELETE p", uri=d["uri"])
        await tx.run("MATCH (d:Public:LegalDocument {akn_uri: $uri}) DETACH DELETE d", uri=d["uri"])
        # label comes from the fixed map above, never from data.
        await tx.run(f"CREATE (d:Public:LegalDocument:{label}) SET d = $doc", doc=doc)
        await tx.run(
            """UNWIND $rows AS row
               CREATE (p:Public:Provision {akn_uri: $uri, eId: row.e_id, key: row.key,
                       kind: row.kind, num: row.num, heading: row.heading, is_public: true})""",
            rows=provisions, uri=d["uri"])
        await tx.run(
            """MATCH (d:LegalDocument {akn_uri: $uri})
               UNWIND $rows AS row
               WITH d, row WHERE row.parent_key IS NULL
               MATCH (p:Provision {key: row.key}) MERGE (d)-[:CONTAINS]->(p)""",
            rows=provisions, uri=d["uri"])
        await tx.run(
            """UNWIND $rows AS row
               WITH row WHERE row.parent_key IS NOT NULL
               MATCH (a:Provision {key: row.parent_key}), (b:Provision {key: row.key})
               MERGE (a)-[:CONTAINS]->(b)""",
            rows=provisions)

    async with graph._driver.session() as session:
        await session.execute_write(work)


async def _write_edges(pool, graph) -> int:
    """Citations and lifecycle edges whose target is loaded; others wait for it."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT d.akn_work_uri AS src_uri, e.src_e_id, e.rel_type, e.dst_work_uri, e.dst_e_id,
                      e.method, e.confidence
                 FROM public.public_legal_edges e
                 JOIN public.public_documents d ON d.doc_id = e.src_doc_id
                WHERE d.akn_work_uri IS NOT NULL AND d.source_format <> 'sample'""")
    written = 0
    async with graph._driver.session() as session:
        for rel in _EDGE_TYPES:
            batch = [dict(r) for r in rows if r["rel_type"] == rel]
            for src_provision in (True, False):
                for dst_provision in (True, False):
                    part = [r for r in batch
                            if bool(r["src_e_id"]) == src_provision
                            and bool(r["dst_e_id"]) == dst_provision]
                    if not part:
                        continue
                    for r in part:
                        r["src"] = provision_key(r["src_uri"], r["src_e_id"]) if src_provision else r["src_uri"]
                        r["dst"] = provision_key(r["dst_work_uri"], r["dst_e_id"]) if dst_provision \
                            else r["dst_work_uri"]
                    a = "(a:Provision {key: row.src})" if src_provision else "(a:LegalDocument {akn_uri: row.src})"
                    b = "(b:Provision {key: row.dst})" if dst_provision else "(b:LegalDocument {akn_uri: row.dst})"
                    result = await session.run(
                        f"""UNWIND $rows AS row MATCH {a}, {b}
                            MERGE (a)-[r:{rel}]->(b)
                            SET r.method = row.method, r.confidence = row.confidence
                            RETURN count(r) AS n""", rows=part)
                    written += (await result.single())["n"]
    return written


async def sync_after_load(cfg, pool) -> None:
    """For the corpus loaders: a graph that is down must not fail a load."""
    from ..graph import Graph

    graph = Graph(cfg)
    try:
        print(f"graph: {await sync(pool, graph)}")
    except Exception as exc:
        log().warning("graph sync failed: %s", exc)
        print(f"graph not updated ({exc}); run: python -m app.rag.graph_sync")
    finally:
        await graph.close()


async def main() -> None:
    from .. import db as dbx
    from ..config import load
    from ..graph import Graph

    cfg = load()
    pool = await dbx.init_pool(cfg.database_url)
    graph = Graph(cfg)
    try:
        print(await sync(pool, graph))
    finally:
        await graph.close()
        await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
