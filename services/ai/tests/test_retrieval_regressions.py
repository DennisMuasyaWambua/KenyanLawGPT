"""Regressions for three retrieval faults:

1. restricted and replaced firm documents reached research and drafting;
2. a law that had merely been amended or distinguished vanished from search;
3. keyword search required every word, so ordinary questions matched nothing.

Requires live Postgres (public migrations applied) + Neo4j, like the leakage
suite:  make test-integration
"""
from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("WAKILI_INTEGRATION") != "1",
    reason="integration suite: needs Postgres+Neo4j (run via `make test-integration`)",
)

TENANT = "cccccccc-3333-4333-8333-cccccccccccc"
UPLOADER = "11111111-1111-4111-8111-111111111111"
SHARED_WITH = "22222222-2222-4222-8222-222222222222"
OUTSIDER = "33333333-3333-4333-8333-333333333333"
TEAMMATE = "44444444-4444-4444-8444-444444444444"   # on the matter's team
REMOVED = "55555555-5555-4555-8555-555555555555"    # was on the team, removed

MIGRATIONS = Path(__file__).resolve().parents[3] / "infra" / "migrations" / "tenant"

# marker -> (restricted, superseded, shared with SHARED_WITH, on the matter)
DOCS = {
    "OPENMARKER": (False, False, False, True),
    "SECRETMARKER": (True, False, False, True),
    "SHAREDMARKER": (True, False, True, True),
    "OLDVERSIONMARKER": (False, True, False, True),
    "FIRMMARKER": (False, False, False, False),     # on no matter: firm-wide
}
QUESTION = "What is our settlement strategy for the severance dispute?"


@pytest.fixture(scope="module")
def loop():
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


@pytest.fixture(scope="module")
def env(loop):
    """A firm with one document of each visibility, the sample public corpus,
    and the real gRPC services listening on a local port."""
    import grpc

    from app import db as dbx
    from app.config import load
    from app.drafting import DraftingEngine
    from app.embeddings import HashingEmbedder
    from app.graph import Graph, TenantScopedGraphQuery
    from app.ingestion.pipeline import IngestionPipeline
    from app.llm import MockProvider
    from app.reasoning import ReasoningEngine
    from app.retrieval import RetrievalOrchestrator
    from app.server import DraftingService, ReasoningService, RetrievalService
    from app.tenancy import schema_for
    from wakili.v1 import drafting_pb2_grpc, reasoning_pb2_grpc, retrieval_pb2_grpc

    file_id = str(uuid.uuid4())

    async def _setup():
        cfg = load()
        object.__setattr__(cfg, "ingest_offline_samples", True)
        pool = await dbx.init_pool(cfg.database_url)
        graph = Graph(cfg)
        await graph.ensure_indexes()
        embedder = HashingEmbedder(cfg.embedding_dim)
        llm = MockProvider()
        retriever = RetrievalOrchestrator(pool, graph, embedder, llm, cfg)
        pipeline = IngestionPipeline(pool, graph, embedder, cfg)
        await pipeline.run()

        schema = schema_for(TENANT)
        async with pool.acquire() as conn:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await conn.execute(f'CREATE SCHEMA "{schema}"')
            for migration in sorted(MIGRATIONS.glob("*.sql")):
                async with conn.transaction():
                    await conn.execute(f'SET LOCAL search_path = "{schema}", public')
                    await conn.execute(migration.read_text())

        ids = {}
        async with dbx.tenant_tx(pool, TENANT) as conn:
            for uid in (UPLOADER, SHARED_WITH, OUTSIDER, TEAMMATE, REMOVED):
                await conn.execute(
                    "INSERT INTO users (id, email, full_name, role, status, password_hash) "
                    "VALUES ($1,$2,'t','associate','active','x')", uid, f"{uid}@t.test")
            await conn.execute(
                "INSERT INTO files (id, reference, title, created_by) VALUES ($1,'R-1','Severance',$2)",
                file_id, UPLOADER)
            await conn.execute("INSERT INTO matter_members (file_id, user_id, access) VALUES "
                               "($1, $2, 'member'), ($1, $3, 'member')", file_id, TEAMMATE, REMOVED)
            await conn.execute("UPDATE matter_members SET revoked_at = now() WHERE user_id = $1", REMOVED)
            for marker, (restricted, superseded, shared, on_matter) in DOCS.items():
                doc_id = ids[marker] = str(uuid.uuid4())
                await conn.execute(
                    "INSERT INTO archives (id, file_id, filename, object_key, doc_kind, uploaded_by, "
                    "ingest_status, restricted, superseded) "
                    "VALUES ($1,$2,$3,$4,'precedent_note',$5,'ingested',$6,$7)",
                    doc_id, file_id if on_matter else None, f"{marker}.txt", f"tenants/{TENANT}/{doc_id}",
                    UPLOADER, restricted, superseded)
                if shared:
                    await conn.execute(
                        "INSERT INTO archive_shares (archive_id, user_id) VALUES ($1,$2)",
                        doc_id, SHARED_WITH)
                text = f"Settlement strategy for the severance dispute. {marker}"
                [vector] = await embedder.embed([text])
                await dbx.insert_chunks(conn, doc_id, [text], [vector])
        for marker, doc_id in ids.items():
            if not DOCS[marker][3]:
                continue
            await graph.write(
                TenantScopedGraphQuery(TENANT)
                .merge_node("m", "File", {"id": file_id})
                .merge_node("d", "Archive", {"id": doc_id})
                .merge_rel("m", "LINKED_TO", "d")
                .build())

        server = grpc.aio.server()
        retrieval_pb2_grpc.add_RetrievalServiceServicer_to_server(RetrievalService(retriever), server)
        reasoning_pb2_grpc.add_ReasoningServiceServicer_to_server(
            ReasoningService(ReasoningEngine(pool, graph, retriever, llm, cfg)), server)
        drafting_pb2_grpc.add_DraftingServiceServicer_to_server(
            DraftingService(DraftingEngine(pool, retriever, llm, cfg)), server)
        port = server.add_insecure_port("127.0.0.1:0")
        await server.start()
        channel = grpc.aio.insecure_channel(f"127.0.0.1:{port}")
        return {"pool": pool, "graph": graph, "embedder": embedder, "pipeline": pipeline,
                "server": server, "channel": channel, "ids": ids, "file_id": file_id}

    state = loop.run_until_complete(_setup())
    state["loop"] = loop
    yield state

    async def _teardown():
        await state["channel"].close()
        await state["server"].stop(None)
        await state["graph"].close()
        await state["pool"].close()

    loop.run_until_complete(_teardown())


# --- 1. document visibility ---------------------------------------------------

def _metadata(user_id, sees_all):
    md = [("x-tenant-id", TENANT)]
    if user_id:
        md.append(("x-user-id", user_id))
    if sees_all:
        md.append(("x-user-sees-all", "true"))
    return md


async def _sources(env, rpc, user_id, sees_all):
    """Which firm documents one AI call surfaced, as the set of their markers."""
    from wakili.v1 import (common_pb2, drafting_pb2, drafting_pb2_grpc, reasoning_pb2,
                           reasoning_pb2_grpc, retrieval_pb2, retrieval_pb2_grpc)

    tenant = common_pb2.TenantContext(tenant_id=TENANT)
    md = _metadata(user_id, sees_all)
    ch = env["channel"]
    found, node_ids = [], []
    if rpc in ("Retrieve", "RetrieveStream"):
        stub = retrieval_pb2_grpc.RetrievalServiceStub(ch)
        req = retrieval_pb2.TenantScopedQuery(tenant=tenant, query=QUESTION, top_k=12)
        if rpc == "Retrieve":
            res = await stub.Retrieve(req, metadata=md)
            found = [c.text for c in res.chunks] + [res.answer]
        else:
            async for ev in stub.RetrieveStream(req, metadata=md):
                found += [c.text for c in ev.chunks] + [ev.text]
    elif rpc in ("Reason", "ReasonStream"):
        stub = reasoning_pb2_grpc.ReasoningServiceStub(ch)
        req = reasoning_pb2.ReasoningRequest(tenant=tenant, query=QUESTION, file_id=env["file_id"])
        events = []
        if rpc == "Reason":
            events = [await stub.Reason(req, metadata=md)]
            found.append(events[0].answer)
        else:
            async for ev in stub.ReasonStream(req, metadata=md):
                events.append(ev)
                found.append(ev.text)
        for ev in events:
            found += [c.text for c in ev.context]
            node_ids += [n for s in ev.steps for n in s.node_ids]
    else:
        stub = drafting_pb2_grpc.DraftingServiceStub(ch)
        req = drafting_pb2.DraftRequest(tenant=tenant, instructions=QUESTION,
                                        file_id=env["file_id"])
        async for ev in stub.DraftDocument(req, metadata=md):
            found += [p.citation for p in ev.citations] + [ev.text]

    blob = " ".join(found)
    # The reasoning trace must not even name a hidden document's id.
    return {m for m, doc_id in env["ids"].items() if m in blob or doc_id in node_ids}


@pytest.mark.parametrize("rpc", ["Retrieve", "RetrieveStream", "Reason", "ReasonStream", "DraftDocument"])
@pytest.mark.parametrize("who,user_id,sees_all,expected", [
    # Matter documents: only the matter's team (plus uploader, shares, Managing
    # Partner). Documents on no matter: the whole firm.
    ("no user identity", None, False, {"FIRMMARKER"}),
    ("associate not on the team", OUTSIDER, False, {"FIRMMARKER"}),
    ("removed from the team", REMOVED, False, {"FIRMMARKER"}),
    ("team member", TEAMMATE, False, {"FIRMMARKER", "OPENMARKER"}),
    ("shared-with user", SHARED_WITH, False, {"FIRMMARKER", "SHAREDMARKER"}),
    ("uploader", UPLOADER, False, {"FIRMMARKER", "OPENMARKER", "SECRETMARKER", "SHAREDMARKER"}),
    ("managing partner", OUTSIDER, True, {"FIRMMARKER", "OPENMARKER", "SECRETMARKER", "SHAREDMARKER"}),
])
def test_ai_only_sees_documents_the_user_may_see(env, rpc, who, user_id, sees_all, expected):
    assert env["loop"].run_until_complete(_sources(env, rpc, user_id, sees_all)) == expected, who


# --- 2. amended and distinguished law stays searchable ------------------------

async def _public_ids(env, query, include_superseded=False):
    from app import db as dbx

    [vector] = await env["embedder"].embed([query])
    rows = await dbx.search_public_chunks(env["pool"], vector, 100, include_superseded)
    return {r["doc_id"] for r in rows}


def test_amended_and_distinguished_law_is_retrieved_by_default(env):
    ids = env["loop"].run_until_complete(_public_ids(env, "unfair termination remedies"))
    assert "act-2007-11-employment" in ids            # amended, still in force
    assert "case-2013-eklr-walter-ogal-anuro" in ids  # distinguished, still good law


@pytest.mark.parametrize("rel,status,visible", [
    ("AMENDS", "amended", True),
    ("DISTINGUISHES", "distinguished", True),
    ("REPEALS", "repealed", False),
    ("OVERTURNS", "overturned", False),
    ("SUPERSEDED_BY", "superseded", False),
])
@pytest.mark.parametrize("earlier", [None, "DISTINGUISHES"])
def test_treatment_decides_whether_law_is_still_served(env, rel, status, visible, earlier):
    """A later repeal or overturning must also apply to a document that was
    already amended or distinguished; otherwise it would be served as good law."""
    from app.ingestion.models import LegalDocument, Relation, RunReport

    run_id = uuid.uuid4().hex[:8]
    target = f"test-target-{run_id}"

    def doc(doc_id, relations=()):
        return LegalDocument(doc_id=doc_id, title=doc_id, doc_type="case_law", source_url="",
                             full_text=f"zebra crossing doctrine {doc_id}",
                             relations=list(relations))

    async def scenario():
        report = RunReport(source_type="test")
        pipeline = env["pipeline"]
        try:
            await pipeline._ingest_doc(doc(target), report)
            if earlier:
                await pipeline._ingest_doc(
                    doc(f"test-first-{run_id}", [Relation(rel_type=earlier, target_doc_id=target)]), report)
            await pipeline._ingest_doc(
                doc(f"test-second-{run_id}", [Relation(rel_type=rel, target_doc_id=target)]), report)
            assert not report.errors
            async with env["pool"].acquire() as conn:
                stored = await conn.fetchval(
                    "SELECT status FROM public.public_documents WHERE doc_id = $1", target)
            default = await _public_ids(env, f"zebra crossing doctrine {target}")
            historical = await _public_ids(env, f"zebra crossing doctrine {target}", True)
            return stored, target in default, target in historical
        finally:
            async with env["pool"].acquire() as conn:
                await conn.execute("DELETE FROM public.public_documents WHERE doc_id LIKE '%' || $1", run_id)
            await env["graph"]._run_internal(
                "MATCH (d:Public) WHERE d.doc_id ENDS WITH $run DETACH DELETE d", {"run": run_id})

    # An earlier "distinguished" outlives a later amendment, which is weaker news.
    expected = "distinguished" if earlier and rel == "AMENDS" else status
    stored, in_default, in_historical = env["loop"].run_until_complete(scenario())
    assert (stored, in_default, in_historical) == (expected, visible, True)


# --- 3. keyword search on ordinary questions ----------------------------------

FULL_QUESTION = "What are the remedies for unfair termination under the Employment Act?"


def test_full_question_gets_keyword_hits_best_match_first(env):
    from app import db as dbx

    rows = env["loop"].run_until_complete(
        dbx.search_public_chunks_lexical(env["pool"], FULL_QUESTION, 5, False))
    assert rows, "a plain-English question matched nothing"
    assert rows[0]["doc_id"] == "act-2007-11-employment"


def test_full_question_gets_keyword_hits_in_firm_documents(env):
    from app import db as dbx

    async def search():
        async with dbx.tenant_tx(env["pool"], TENANT) as conn:
            return await dbx.search_tenant_chunks_lexical(conn, QUESTION, 10)

    assert env["loop"].run_until_complete(search())


def test_matching_more_of_the_question_beats_repeating_one_word(env):
    from app import db as dbx
    from app.ingestion.models import LegalDocument, RunReport

    run_id = uuid.uuid4().hex[:8]
    texts = {f"repeats-{run_id}": "giraffe " * 40,
             f"covers-{run_id}": "giraffe enclosure licence renewal"}

    async def scenario():
        try:
            for doc_id, text in texts.items():
                await env["pipeline"]._ingest_doc(
                    LegalDocument(doc_id=doc_id, title=doc_id, doc_type="gazette",
                                  source_url="", full_text=text), RunReport(source_type="test"))
            return await dbx.search_public_chunks_lexical(
                env["pool"], "How is a giraffe enclosure licence renewal done?", 5, False)
        finally:
            async with env["pool"].acquire() as conn:
                await conn.execute("DELETE FROM public.public_documents WHERE doc_id LIKE '%' || $1", run_id)
            await env["graph"]._run_internal(
                "MATCH (d:Public) WHERE d.doc_id ENDS WITH $run DETACH DELETE d", {"run": run_id})

    rows = env["loop"].run_until_complete(scenario())
    ranked = [r["doc_id"] for r in rows if r["doc_id"].endswith(run_id)]
    assert ranked == [f"covers-{run_id}", f"repeats-{run_id}"]


@pytest.mark.parametrize("query", ["", "   ", "the of and", "'; DROP TABLE x; --", "a & b | !c :*"])
def test_odd_queries_do_not_break_keyword_search(env, query):
    from app import db as dbx

    rows = env["loop"].run_until_complete(
        dbx.search_public_chunks_lexical(env["pool"], query, 5, False))
    assert isinstance(rows, list)
