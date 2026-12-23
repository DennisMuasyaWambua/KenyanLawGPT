"""Drafting and ingestion against real Postgres + Neo4j (make test-integration)."""
from __future__ import annotations

import uuid

import pytest

from tests.test_retrieval_regressions import (  # noqa: F401  (fixtures)
    OUTSIDER, TEAMMATE, TENANT, UPLOADER, env, loop, pytestmark)

from app.tenancy import Viewer, viewer_var


class RecordingLLM:
    def __init__(self, reply="Draft [1].", truncated=False):
        self.reply, self.truncated, self.prompt = reply, truncated, ""

    async def complete(self, system, prompt, max_tokens=2048, fast=False):
        return "case_law_research"

    async def stream(self, system, prompt, max_tokens=8192):
        from app.llm import _note_truncated

        self.prompt = prompt
        yield self.reply
        if self.truncated:
            _note_truncated("length")


@pytest.fixture(scope="module")
def firm(env):
    """Two clients' files, each with a document, plus one unattached precedent."""
    from app import db as dbx

    ids = {"a": str(uuid.uuid4()), "b": str(uuid.uuid4())}

    async def setup():
        async with env["pool"].acquire() as conn:
            await conn.execute(
                """INSERT INTO public.tenants (id, name, slug, schema_name)
                   VALUES ($1::uuid, 'Kamau & Co Advocates', 'kamau-test', $2)
                   ON CONFLICT (id) DO NOTHING""",
                TENANT, "tenant_" + TENANT.replace("-", ""))
        async with dbx.tenant_tx(env["pool"], TENANT) as conn:
            await conn.execute("UPDATE users SET full_name = 'Jane Advocate' WHERE id = $1", OUTSIDER)
            client = str(uuid.uuid4())
            await conn.execute("INSERT INTO clients (id, name) VALUES ($1, 'Alpha Millers Ltd')", client)
            for key, file_id in ids.items():
                await conn.execute(
                    "INSERT INTO files (id, reference, title, created_by, client_id, assigned_to) "
                    "VALUES ($1,$2,'Boundary dispute',$3,$4,$5)",
                    file_id, f"KC/{key}", UPLOADER, client if key == "a" else None,
                    OUTSIDER if key == "a" else None)
            for marker, file_id in (("CLIENTAONLY", ids["a"]), ("CLIENTBONLY", ids["b"]),
                                    ("HOUSEPRECEDENT", None)):
                doc = str(uuid.uuid4())
                await conn.execute(
                    "INSERT INTO archives (id, file_id, filename, object_key, doc_kind, uploaded_by) "
                    "VALUES ($1,$2,$3,$3,'other',$4)", doc, file_id, f"{marker}.txt", UPLOADER)
                text = f"boundary encroachment surveyor beacon report {marker}"
                [vector] = await env["embedder"].embed([text])
                await dbx.insert_chunks(conn, doc, [text], [vector])

    env["loop"].run_until_complete(setup())
    yield ids

    async def teardown():
        async with env["pool"].acquire() as conn:
            await conn.execute("DELETE FROM public.tenants WHERE id = $1::uuid", TENANT)

    env["loop"].run_until_complete(teardown())


def _draft(env, llm, doc_type="demand_letter", **kwargs):
    from app.config import load
    from app.drafting import DraftingEngine
    from app.retrieval import RetrievalOrchestrator

    cfg = load()
    retriever = RetrievalOrchestrator(env["pool"], env["graph"], env["embedder"], llm, cfg)
    engine = DraftingEngine(env["pool"], retriever, llm, cfg)

    async def go():
        viewer_var.set(Viewer(user_id=UPLOADER))
        stream, citations, warnings = await engine.draft(
            TENANT, doc_type, "boundary encroachment surveyor beacon report", **kwargs)
        text = "".join([t async for t in stream])
        return text, citations, warnings

    return env["loop"].run_until_complete(go())


def _markers(citations):
    blob = " ".join(c.text for c in citations)
    return {m for m in ("CLIENTAONLY", "CLIENTBONLY", "HOUSEPRECEDENT") if m in blob}


def test_draft_for_one_file_never_uses_another_clients_documents(env, firm):
    _, citations, _ = _draft(env, RecordingLLM(), file_id=firm["a"])
    assert _markers(citations) == {"CLIENTAONLY", "HOUSEPRECEDENT"}


def test_draft_without_a_file_uses_only_unattached_documents(env, firm):
    _, citations, _ = _draft(env, RecordingLLM())
    assert _markers(citations) == {"HOUSEPRECEDENT"}


def test_model_is_given_the_real_facts(env, firm):
    llm = RecordingLLM()
    _draft(env, llm, file_id=firm["a"], opposing_party="Beta Estates Ltd")
    for fact in ("Kamau & Co Advocates", "Jane Advocate", "Alpha Millers Ltd",
                 "Beta Estates Ltd", "KC/a", "[FIRM ADDRESS]"):
        assert fact in llm.prompt, fact


def test_clauses_follow_the_document_type(env, firm):
    from app import db as dbx

    async def add():
        async with dbx.tenant_tx(env["pool"], TENANT) as conn:
            for category in ("boilerplate", "affidavit"):
                await conn.execute(
                    "INSERT INTO clause_library (id, title, category, body, created_by) "
                    "VALUES ($1,$2,$3,$4,$5)", str(uuid.uuid4()), category, category,
                    f"CLAUSE-{category}", UPLOADER)

    env["loop"].run_until_complete(add())
    for doc_type, expected, absent in (("contract", "CLAUSE-boilerplate", "CLAUSE-affidavit"),
                                       ("affidavit", "CLAUSE-affidavit", "CLAUSE-boilerplate")):
        llm = RecordingLLM()
        _draft(env, llm, doc_type=doc_type)
        assert expected in llm.prompt and absent not in llm.prompt


def test_bad_citations_truncation_and_missing_file_are_reported(env, firm):
    _, citations, warnings = _draft(env, RecordingLLM("See [99].", truncated=True),
                                    file_id=str(uuid.uuid4()))
    text = " ".join(warnings)
    assert "[99]" in text and "INCOMPLETE" in text and "file's details" in text


def test_clean_draft_has_no_warnings(env, firm):
    assert _draft(env, RecordingLLM(), file_id=firm["a"])[2] == []


def test_graph_findings_reach_the_model_when_search_fills_the_list(env):
    from app.reasoning import ReasoningEngine
    from app.retrieval import RankedChunk

    def chunk(i, via):
        return RankedChunk(chunk_id=str(i), text="t", score=1, source_type="PUBLIC",
                           source_id=f"{via}-{i}")

    class Retriever:
        async def retrieve(self, *a, **k):
            return [chunk(i, "search") for i in range(8)], "case_law_research"

    class Engine(ReasoningEngine):
        async def _chunks_for_docs(self, doc_ids):
            return [chunk(i, "graph") for i in range(5)]

    engine = Engine(env["pool"], env["graph"], Retriever(), RecordingLLM(), None)
    _, evidence = env["loop"].run_until_complete(engine.gather(TENANT, "q"))
    sources = [c.source_id.split("-")[0] for c in evidence]
    assert (sources.count("search"), sources.count("graph")) == (5, 3)


def _law(doc_id, text):
    from app.ingestion.models import LegalDocument

    return LegalDocument(doc_id=doc_id, title=doc_id, doc_type="gazette", source_url="", full_text=text)


async def _state(env, doc_id):
    async with env["pool"].acquire() as conn:
        return [tuple(r) for r in await conn.fetch(
            """SELECT d.doc_id, d.status, count(v.id), min(v.embedding_model)
               FROM public.public_documents d LEFT JOIN public.public_vectors v USING (doc_id)
               WHERE d.doc_id LIKE $1 || '%' GROUP BY d.doc_id, d.status ORDER BY d.doc_id""", doc_id)]


@pytest.mark.parametrize("broken", ["embedder", "graph"])
def test_failed_ingest_leaves_nothing_and_is_retried(env, broken):
    from app.ingestion.models import RunReport
    from app.ingestion.pipeline import IngestionPipeline

    doc_id = f"test-atomic-{uuid.uuid4().hex[:8]}"
    pipeline = env["pipeline"]

    async def boom(*a, **k):
        raise RuntimeError("boom")

    async def go():
        report = RunReport(source_type="test")
        await pipeline._ingest_doc(_law(doc_id, "first version"), report)
        bad = IngestionPipeline(env["pool"], env["graph"], env["embedder"], pipeline.cfg)
        if broken == "embedder":
            bad.embedder = type("E", (), {"name": env["embedder"].name, "embed": boom})()
        else:
            bad.writer.upsert_document = boom
        with pytest.raises(RuntimeError):
            await bad._ingest_doc(_law(doc_id, "second version"), report)
        after_failure = await _state(env, doc_id)
        await pipeline._ingest_doc(_law(doc_id, "second version"), report)
        return after_failure, await _state(env, doc_id)

    after_failure, after_retry = env["loop"].run_until_complete(go())
    model = env["embedder"].name
    assert after_failure == [(doc_id, "current", 1, model)]
    assert after_retry == [(doc_id, "current", 1, model), (f"{doc_id}@v1", "superseded", 1, model)]


def test_changing_the_embedding_model_reembeds_without_a_new_version(env):
    from app.embeddings import HashingEmbedder
    from app.ingestion.models import RunReport
    from app.ingestion.pipeline import IngestionPipeline
    from app.reembed import reembed_all, stale_vector_count

    doc_id = f"test-model-{uuid.uuid4().hex[:8]}"
    newer = HashingEmbedder(env["embedder"].dim)
    newer.name = "newer-model"

    async def go():
        report = RunReport(source_type="test")
        await env["pipeline"]._ingest_doc(_law(doc_id, "same text"), report)
        pipeline = IngestionPipeline(env["pool"], env["graph"], newer, env["pipeline"].cfg)
        await pipeline._ingest_doc(_law(doc_id, "same text"), report)
        after = await _state(env, doc_id)
        await reembed_all(env["pool"], newer)
        stale = await stale_vector_count(env["pool"], "newer-model")
        await reembed_all(env["pool"], env["embedder"])
        return after, stale

    after, stale = env["loop"].run_until_complete(go())
    assert after == [(doc_id, "current", 1, "newer-model")] and stale == 0


def test_failed_live_crawl_never_loads_sample_law(env):
    import httpx

    from app.ingestion.pipeline import IngestionPipeline

    cfg = env["pipeline"].cfg
    pipeline = IngestionPipeline(env["pool"], env["graph"], env["embedder"], cfg)
    ingested = []

    async def record(doc, report):
        ingested.append(doc.doc_id)

    async def offline(*a, **k):
        raise httpx.ConnectError("no network")

    pipeline._ingest_doc = record
    object.__setattr__(cfg, "ingest_offline_samples", False)
    original = httpx.AsyncClient.get
    httpx.AsyncClient.get = offline
    try:
        reports = env["loop"].run_until_complete(pipeline.run())
    finally:
        httpx.AsyncClient.get = original
        object.__setattr__(cfg, "ingest_offline_samples", True)
    assert ingested == [] and all(r.errors for r in reports)


def test_judge_summary_ignores_files_with_filings_the_user_cannot_see(env):
    from app.graph import TenantScopedGraphQuery
    from app.judge import JudgeReasoner

    files = {"open": str(uuid.uuid4()), "closed": str(uuid.uuid4())}
    judge = f"Test Judge {uuid.uuid4().hex[:8]}"  # the graph outlives a test run

    async def go():
        graph = env["graph"]
        for key, filing in (("open", env["ids"]["OPENMARKER"]), ("closed", env["ids"]["SECRETMARKER"])):
            await graph.write(
                TenantScopedGraphQuery(TENANT)
                .merge_node("m", "File", {"id": files[key]}, {"judge_name": judge})
                .merge_node("s", "Submission", {"id": filing})
                .merge_node("o", "Outcome", {"id": files[key] + ":o"}, {"result": "won"})
                .merge_rel("s", "FILED_IN", "m").merge_rel("m", "RESULTED_IN", "o").build())
        reasoner = JudgeReasoner(env["pool"], graph, env["pipeline"].cfg)
        out = []
        for viewer in (Viewer(user_id=OUTSIDER), Viewer(user_id=TEAMMATE), Viewer(user_id=UPLOADER)):
            viewer_var.set(viewer)
            out.append((await reasoner.tenant_pattern(TENANT, judge))[0])
        return out

    # Both filings belong to the regression matter. Off its team: neither counts
    # (an outcome would reveal the matter's documents). On it: the open one.
    # The uploader: both.
    assert env["loop"].run_until_complete(go()) == [0, 1, 2]


def test_as_of_date_reaches_retrieval_over_grpc(env):
    from wakili.v1 import common_pb2, retrieval_pb2, retrieval_pb2_grpc

    async def go(as_of):
        stub = retrieval_pb2_grpc.RetrievalServiceStub(env["channel"])
        res = await stub.Retrieve(
            retrieval_pb2.TenantScopedQuery(
                tenant=common_pb2.TenantContext(tenant_id=TENANT),
                query="employment termination", top_k=30, as_of=as_of),
            metadata=[("x-tenant-id", TENANT)])
        return {c.provenance.source_id for c in res.chunks}

    async def stamp(value):
        async with env["pool"].acquire() as conn:
            await conn.execute(
                "UPDATE public.public_documents SET effective_date = $1::date "
                "WHERE doc_id = 'act-2007-11-employment'", value)

    from datetime import date
    try:
        env["loop"].run_until_complete(stamp(date(2008, 6, 2)))
        assert "act-2007-11-employment" not in env["loop"].run_until_complete(go("2001-01-01"))
        assert "act-2007-11-employment" in env["loop"].run_until_complete(go("2020-01-01"))
    finally:
        env["loop"].run_until_complete(stamp(None))
