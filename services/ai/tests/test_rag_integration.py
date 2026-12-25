"""Phase 3 against real Postgres and Neo4j: exact lookup, graph sync, expansion,
matter dates and the retrieval audit."""
from __future__ import annotations

import asyncio
import json
import os
import uuid
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("WAKILI_INTEGRATION") != "1",
                                reason="integration suite: needs Postgres+Neo4j")

TENANT = "cccccccc-3333-4333-8333-cccccccccccc"
ACT = "/akn/ke/act/2099/901"
LATER = "/akn/ke/act/2099/902"
MIGRATIONS = Path(__file__).resolve().parents[3] / "infra" / "migrations" / "tenant"


def akn(number: int, title: str, body: str, meta: str = "") -> bytes:
    return f"""<akomaNtoso xmlns="http://docs.oasis-open.org/legaldocml/ns/akn/3.0"><act name="act">
      <meta><identification><FRBRWork><FRBRuri value="/akn/ke/act/2099/{number}"/><FRBRalias value="{title}" name="title"/></FRBRWork>
      <FRBRExpression><FRBRuri value="/akn/ke/act/2099/{number}/eng@2099-01-01"/>
      <FRBRdate date="2099-01-01"/><FRBRlanguage language="eng"/></FRBRExpression></identification>{meta}</meta>
      <body>{body}</body></act></akomaNtoso>""".encode()


BODY = """<section eId="sec_45"><num>45</num><heading>Quorvex termination</heading>
  <subsection eId="sec_45__subsec_1"><num>(1)</num><content><p>No employer shall terminate a
  quorvex contract unfairly.</p></content></subsection>
  <subsection eId="sec_45__subsec_2"><num>(2)</num><content><p>The employer must prove that the
  reason is valid, subject to <ref href="/akn/ke/act/2099/901#sec_46">section 46</ref>.</p></content></subsection>
</section>
<section eId="sec_46"><num>46</num><heading>Excluded grounds</heading>
  <content><p>Pregnancy is never a fair reason.</p></content></section>"""

AMENDING = f"""<analysis><passiveModifications/><activeModifications><textualMod type="substitution">
  <destination href="{ACT}#sec_45"/></textualMod></activeModifications></analysis>"""


@pytest.fixture(scope="module")
def env():
    from app import db as dbx
    from app.akn.parser import parse_akn
    from app.akn.store import upsert_akn
    from app.config import load
    from app.embeddings import HashingEmbedder
    from app.graph import Graph
    from app.llm import MockProvider
    from app.rag.graph_sync import sync
    from app.retrieval import RetrievalOrchestrator
    from app.tenancy import schema_for

    loop = asyncio.new_event_loop()
    ids = {k: str(uuid.uuid4()) for k in ("member", "outsider", "client", "file", "doc")}

    async def setup():
        cfg = load()
        pool, graph = await dbx.init_pool(cfg.database_url), Graph(cfg)
        embedder = HashingEmbedder(cfg.embedding_dim)
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM public_documents WHERE akn_work_uri = ANY($1)", [ACT, LATER])
            await upsert_akn(conn, parse_akn(akn(901, "Quorvex Act", BODY)), embedder)
            await upsert_akn(conn, parse_akn(akn(
                902, "Quorvex (Amendment) Act",
                '<section eId="sec_2"><num>2</num><content><p>Zzz.</p></content></section>', AMENDING)),
                embedder)
            schema = schema_for(TENANT)
            await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await conn.execute(f'CREATE SCHEMA "{schema}"')
            for migration in sorted(MIGRATIONS.glob("*.sql")):
                async with conn.transaction():
                    await conn.execute(f'SET LOCAL search_path = "{schema}", public')
                    await conn.execute(migration.read_text())
        async with dbx.tenant_tx(pool, TENANT) as conn:
            for who in ("member", "outsider"):
                await conn.execute(
                    "INSERT INTO users (id, email, full_name, role, status, password_hash) "
                    "VALUES ($1,$2,'t','advocate','active','x')", ids[who], f"{who}@p3.test")
            await conn.execute("INSERT INTO clients (id, name) VALUES ($1,'Client')", ids["client"])
            await conn.execute(
                "INSERT INTO files (id, client_id, reference, title, created_by) "
                "VALUES ($1,$2,'P3/1','Matter',$3)",
                ids["file"], ids["client"], ids["member"])
            await conn.execute("INSERT INTO matter_members (file_id, user_id) VALUES ($1,$2)",
                               ids["file"], ids["member"])
            await conn.execute(
                "INSERT INTO deadlines (id, file_id, title, due_at, remind_at, created_by) "
                "VALUES ($1,$2,'Serve Jane Doe','2099-03-04','2099-03-01',$3)",
                str(uuid.uuid4()), ids["file"], ids["member"])
            await conn.execute(
                "INSERT INTO archives (id, file_id, filename, object_key, mime_type, doc_kind, "
                "uploaded_by, ingest_status, ocr_confidence) "
                "VALUES ($1,$2,'n.txt','k','text/plain','precedent_note',$3,'ingested',0.5)",
                ids["doc"], ids["file"], ids["member"])
            text = "Quorvex termination strategy for this matter."
            await dbx.insert_chunks(conn, ids["doc"], [text], await embedder.embed([text]))
        report = await sync(pool, graph)
        assert (await sync(pool, graph))["updated"] == 0, "a second sync must change nothing: " + str(report)
        return pool, graph, RetrievalOrchestrator(pool, graph, embedder, MockProvider(), cfg)

    pool, graph, retriever = loop.run_until_complete(setup())
    yield loop, pool, graph, retriever, ids

    async def teardown():
        from app.rag.graph_sync import sync as resync

        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM public_documents WHERE akn_work_uri = ANY($1)", [ACT, LATER])
            await conn.execute(f'DROP SCHEMA IF EXISTS "{schema_for(TENANT)}" CASCADE')
        await resync(pool, graph)
        await graph.close()
        await pool.close()

    loop.run_until_complete(teardown())
    loop.close()


def run(env, user: str, query: str):
    from app.tenancy import Viewer, viewer_var

    loop, _, _, retriever, ids = env

    async def go():
        viewer_var.set(Viewer(user_id=ids[user]))
        chunks, _ = await retriever.retrieve(TENANT, query, top_k=8)
        return chunks

    return loop.run_until_complete(go())


def test_named_section_comes_first_and_whole_with_its_amendment(env):
    chunks = run(env, "member", "What does section 45 of the Quorvex Act require?")
    first = chunks[0]
    assert first.source_id == "akn-ke-act-2099-901"
    assert "terminate a" in first.text and "must prove" in first.text, first.text
    assert "[NOTE: changed by Quorvex (Amendment) Act" in first.text
    assert sum("must prove" in c.text for c in chunks) == 1, "the section is given once"


def test_cross_reference_is_followed(env):
    chunks = run(env, "member", "What does section 45 of the Quorvex Act require?")
    assert any("Pregnancy is never a fair reason" in c.text for c in chunks)


def test_matter_dates_reach_the_team_only_and_without_names(env):
    mine = [c for c in run(env, "member", "quorvex termination strategy")
            if c.source_type == "TENANT_PRIVATE"]
    assert "[MATTER DATES: deadline 2099-03-04]" in mine[0].text and "Jane" not in mine[0].text
    assert mine[0].metadata["low_ocr"] == "true"
    assert not [c for c in run(env, "outsider", "quorvex termination strategy")
                if c.source_type == "TENANT_PRIVATE"]


def test_matter_dates_are_the_nairobi_day_and_not_past_ones(env):
    from datetime import datetime, timedelta, timezone

    from app import db as dbx

    loop, pool, _, _, ids = env
    nairobi = timezone(timedelta(hours=3))
    midnight = datetime.now(nairobi).replace(hour=0, minute=0, second=0, microsecond=0)
    rows = [midnight - timedelta(minutes=1), midnight,       # yesterday; today, already begun
            datetime(2099, 1, 2, 0, 30, tzinfo=nairobi)]     # 1 January in UTC

    async def add():
        async with dbx.tenant_tx(pool, TENANT) as conn:
            for due in rows:
                await conn.execute(
                    "INSERT INTO deadlines (id, file_id, title, due_at, remind_at, created_by) "
                    "VALUES ($1,$2,'t',$3,$3,$4)", str(uuid.uuid4()), ids["file"], due, ids["member"])

    loop.run_until_complete(add())
    [mine] = [c for c in run(env, "member", "quorvex termination strategy")
              if c.source_type == "TENANT_PRIVATE"]
    dates = mine.text.split("[MATTER DATES: ")[1]
    assert f"deadline {midnight:%Y-%m-%d}" in dates and "2099-01-02" in dates, dates
    assert f"{midnight - timedelta(days=1):%Y-%m-%d}" not in dates


def test_law_applies_from_its_first_day_and_not_on_the_day_it_is_repealed(env):
    from app.rag.exact import exact_rows

    loop, pool, _, _, _ = env

    async def found(as_of):
        async with pool.acquire() as conn:
            return bool(await exact_rows(conn, "section 46 of the Quorvex Act", False, as_of))

    async def repeal(on):
        async with pool.acquire() as conn:
            await conn.execute("UPDATE public_documents SET repealed_date = $1 WHERE akn_work_uri = $2",
                               on, ACT)

    from datetime import date

    loop.run_until_complete(repeal(date(2099, 6, 1)))
    try:
        answers = [loop.run_until_complete(found(d))
                   for d in ("2098-12-31", "2099-01-01", "2099-05-31", "2099-06-01")]
    finally:
        loop.run_until_complete(repeal(None))
    assert answers == [False, True, True, False]


def test_every_prompt_is_recorded_without_its_text_and_cannot_be_changed(env):
    import asyncpg

    from app import db as dbx
    from app.tenancy import Viewer, viewer_var

    loop, pool, _, retriever, ids = env
    query = "quorvex termination strategy"

    async def go():
        viewer_var.set(Viewer(user_id=ids["member"]))
        chunks, intent = await retriever.retrieve(TENANT, query, top_k=8)
        await retriever.answer_with_judge(TENANT, query, chunks, intent)
        async with dbx.tenant_tx(pool, TENANT) as conn:
            return await conn.fetchrow("SELECT * FROM retrieval_events WHERE user_id = $1", ids["member"])

    row = loop.run_until_complete(go())
    assert row["feature"] == "research" and row["left_server"] is False
    assert [str(f) for f in row["authorized_file_ids"]] == [ids["file"]]
    assert json.loads(row["private_chunks"])[0]["file_id"] == ids["file"]
    assert "strategy" not in row["private_chunks"] + row["public_refs"] + row["query_sha256"]

    async def tamper():
        async with dbx.tenant_tx(pool, TENANT) as conn:
            await conn.execute("DELETE FROM retrieval_events")

    with pytest.raises(asyncpg.PostgresError):
        loop.run_until_complete(tamper())
