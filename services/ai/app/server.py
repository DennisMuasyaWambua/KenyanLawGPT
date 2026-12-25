"""C. Karwitha C.K Advocates AI/RAG service — grpc.aio server (mTLS) + internal health/metrics.

All business traffic is gRPC from the Go gateway. Every RPC re-validates the
TenantContext in the message against the ``x-tenant-id`` channel metadata the
gateway injects — a request whose message and channel identities disagree is
rejected before any data access.
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
import uuid
from typing import Callable, Optional
from pathlib import Path

_GEN = Path(__file__).resolve().parent.parent / "gen"
if str(_GEN) not in sys.path:
    sys.path.insert(0, str(_GEN))

import grpc
from aiohttp import web
from prometheus_client import Counter, generate_latest, CONTENT_TYPE_LATEST

from wakili.v1 import common_pb2, drafting_pb2, drafting_pb2_grpc, ingestion_pb2, \
    ingestion_pb2_grpc, reasoning_pb2, reasoning_pb2_grpc, retrieval_pb2, retrieval_pb2_grpc

from . import db as dbx
from .config import Config, load
from .drafting import DraftingEngine
from .embeddings import make_embedder
from .graph import Graph
from .ingestion.auto_update import AutoUpdateWatcher
from .recordings import RecordingProcessor
from .transcription import LazyTranscriber
from .ingestion.firm_queue import FirmIngestQueue, IngestJob
from .ingestion.judge_profile import JudgeProfiler
from .ingestion.pipeline import IngestionPipeline
from .ingestion.scheduler import IngestionScheduler
from .ingestion.tenant_ingest import TenantIngestor
from .llm import make_llm
from .privacy.detok import Detokenizer
from .privacy.vault import load_master_key
from .logging_setup import init as log_init, log, trace_id_var
from .reasoning import ReasoningEngine
from .reembed import stale_vector_count
from .retrieval import RankedChunk, RetrievalOrchestrator
from .tenancy import TenantValidationError, validate_tenant_id, viewer_from_metadata, viewer_var

RPC_COUNTER = Counter("wakili_ai_rpcs_total", "RPCs handled", ["method", "status"])

_INTENT_TO_PROTO = {
    "statute_lookup": common_pb2.QUERY_INTENT_STATUTE_LOOKUP,
    "case_law_research": common_pb2.QUERY_INTENT_CASE_LAW_RESEARCH,
    "file_reasoning": common_pb2.QUERY_INTENT_FILE_REASONING,
    "drafting": common_pb2.QUERY_INTENT_DRAFTING,
}
_STATUS_TO_PROTO = {
    "current": common_pb2.DOC_STATUS_CURRENT,
    "amended": common_pb2.DOC_STATUS_AMENDED,
    "superseded": common_pb2.DOC_STATUS_SUPERSEDED,
    "overturned": common_pb2.DOC_STATUS_OVERTURNED,
    "distinguished": common_pb2.DOC_STATUS_DISTINGUISHED,
}
_DOCTYPE_TO_KEY = {
    drafting_pb2.DRAFT_DOC_TYPE_PLEADING: "pleading",
    drafting_pb2.DRAFT_DOC_TYPE_AFFIDAVIT: "affidavit",
    drafting_pb2.DRAFT_DOC_TYPE_CONTRACT: "contract",
    drafting_pb2.DRAFT_DOC_TYPE_CORRESPONDENCE: "correspondence",
    drafting_pb2.DRAFT_DOC_TYPE_DEMAND_LETTER: "demand_letter",
}
_STAGE_TO_PROTO = {
    "FETCHING": ingestion_pb2.INGEST_STAGE_FETCHING,
    "PARSING": ingestion_pb2.INGEST_STAGE_PARSING,
    "CHUNKING": ingestion_pb2.INGEST_STAGE_CHUNKING,
    "EMBEDDING": ingestion_pb2.INGEST_STAGE_EMBEDDING,
    "GRAPHING": ingestion_pb2.INGEST_STAGE_GRAPHING,
    "DONE": ingestion_pb2.INGEST_STAGE_DONE,
}


async def check_tenant(tenant_ctx: common_pb2.TenantContext, context: grpc.aio.ServicerContext) -> str:
    """Server-side tenant validation: the message's tenant_id must be a
    canonical UUID AND equal the authenticated channel metadata."""
    md = {k.lower(): v for k, v in context.invocation_metadata() or ()}
    trace_id_var.set(md.get("x-trace-id", ""))
    viewer_var.set(viewer_from_metadata(md))
    try:
        tid = validate_tenant_id(tenant_ctx.tenant_id)
        meta_tid = validate_tenant_id(md.get("x-tenant-id", ""))
    except TenantValidationError as exc:
        await context.abort(grpc.StatusCode.INVALID_ARGUMENT, f"tenant validation: {exc}")
    if tid != meta_tid:
        await context.abort(
            grpc.StatusCode.PERMISSION_DENIED,
            "tenant mismatch between request message and channel metadata",
        )
    return tid


def chunk_to_proto(c: RankedChunk, text: Optional[str] = None) -> common_pb2.ContextChunk:
    return common_pb2.ContextChunk(
        chunk_id=c.chunk_id,
        text=c.text if text is None else text,
        score=c.score,
        provenance=common_pb2.Provenance(
            source_type=(common_pb2.SOURCE_TYPE_PUBLIC if c.source_type == "PUBLIC"
                         else common_pb2.SOURCE_TYPE_TENANT_PRIVATE),
            source_id=c.source_id,
            citation=c.citation,
            source_url=c.source_url,
            status=_STATUS_TO_PROTO.get(c.status, common_pb2.DOC_STATUS_CURRENT),
            court=c.court,
            year=c.year,
        ),
        metadata={k: str(v) for k, v in c.metadata.items()},
    )


async def chunks_out(chunks, detok: Optional[Detokenizer]) -> list:
    """Source snippets for the viewer: private chunks with real values restored."""
    out = []
    for c in chunks:
        text = await detok.text(c.text) if detok and c.source_type != "PUBLIC" else None
        out.append(chunk_to_proto(c, text))
    return out


class _Detok:
    """Builds one Detokenizer per request (None when no vault is configured)."""

    def __init__(self, make_detok: Optional[Callable[[str], Detokenizer]]) -> None:
        self._make = make_detok

    async def detok(self, tid: str, chunks) -> Optional[Detokenizer]:
        """Restores only what the given sources hold."""
        return await self._make(tid).permit(chunks) if self._make else None


async def _plain(pieces):
    async for p in pieces:
        yield p


class RetrievalService(_Detok, retrieval_pb2_grpc.RetrievalServiceServicer):
    def __init__(self, orchestrator: RetrievalOrchestrator,
                 make_detok: Optional[Callable[[str], Detokenizer]] = None) -> None:
        super().__init__(make_detok)
        self.orchestrator = orchestrator

    async def Retrieve(self, request, context):
        tid = await check_tenant(request.tenant, context)
        try:
            t0 = time.perf_counter()
            chunks, intent = await self.orchestrator.retrieve(
                tid, request.query,
                top_k=request.top_k or 12,
                include_superseded=request.include_superseded,
                file_id=request.file_id or None,
                as_of=request.as_of or None,
            )
            t1 = time.perf_counter()
            # answer_with_judge no-ops unless ENABLE_JUDGE_REASONING and the
            # query names a judge, so the standard path is unchanged otherwise.
            answer = await self.orchestrator.answer_with_judge(tid, request.query, chunks, intent)
            detok = await self.detok(tid, chunks)
            if detok:
                answer = await detok.text(answer)
            log().info("Retrieve timing retrieve_ms=%.0f answer_ms=%.0f chunks=%d intent=%s",
                       (t1 - t0) * 1000, (time.perf_counter() - t1) * 1000, len(chunks), intent)
            RPC_COUNTER.labels("Retrieve", "ok").inc()
            return retrieval_pb2.RankedContext(
                chunks=await chunks_out(chunks, detok),
                classified_intent=_INTENT_TO_PROTO.get(intent, common_pb2.QUERY_INTENT_UNSPECIFIED),
                answer=answer,
                trace_id=request.trace_id,
            )
        except Exception:
            RPC_COUNTER.labels("Retrieve", "error").inc()
            log().exception("Retrieve failed")
            await context.abort(grpc.StatusCode.INTERNAL, "retrieval failed")


    async def RetrieveStream(self, request, context):
        """Retrieve with the answer streamed: sources first, then text deltas."""
        tid = await check_tenant(request.tenant, context)
        try:
            t0 = time.perf_counter()
            chunks, intent = await self.orchestrator.retrieve(
                tid, request.query,
                top_k=request.top_k or 12,
                include_superseded=request.include_superseded,
                file_id=request.file_id or None,
                as_of=request.as_of or None,
            )
            t1 = time.perf_counter()
            detok = await self.detok(tid, chunks)
            yield retrieval_pb2.RetrievalEvent(
                chunks=await chunks_out(chunks, detok),
                classified_intent=_INTENT_TO_PROTO.get(intent, common_pb2.QUERY_INTENT_UNSPECIFIED),
                trace_id=request.trace_id,
            )
            first = None
            pieces = self.orchestrator.answer_stream(tid, request.query, chunks, intent)
            async for piece in (detok.stream(pieces) if detok else _plain(pieces)):
                if first is None:
                    first = time.perf_counter()
                yield retrieval_pb2.RetrievalEvent(text=piece)
            done = time.perf_counter()
            log().info("RetrieveStream timing retrieve_ms=%.0f first_token_ms=%.0f answer_ms=%.0f chunks=%d intent=%s",
                       (t1 - t0) * 1000, ((first or done) - t1) * 1000, (done - t1) * 1000, len(chunks), intent)
            RPC_COUNTER.labels("RetrieveStream", "ok").inc()
            yield retrieval_pb2.RetrievalEvent(is_final=True, trace_id=request.trace_id)
        except Exception:
            RPC_COUNTER.labels("RetrieveStream", "error").inc()
            log().exception("RetrieveStream failed")
            await context.abort(grpc.StatusCode.INTERNAL, "retrieval failed")


class ReasoningService(_Detok, reasoning_pb2_grpc.ReasoningServiceServicer):
    def __init__(self, engine: ReasoningEngine,
                 make_detok: Optional[Callable[[str], Detokenizer]] = None) -> None:
        super().__init__(make_detok)
        self.engine = engine

    async def Reason(self, request, context):
        tid = await check_tenant(request.tenant, context)
        try:
            steps, evidence, answer = await self.engine.reason(
                tid, request.query,
                max_hops=request.max_hops or 3,
                file_id=request.file_id or None,
                include_superseded=request.include_superseded,
            )
            detok = await self.detok(tid, evidence)
            if detok:
                answer = await detok.text(answer)
            RPC_COUNTER.labels("Reason", "ok").inc()
            return reasoning_pb2.ReasoningTrace(
                steps=[reasoning_pb2.ReasoningStep(
                    hop=s.hop, description=s.description,
                    node_ids=s.node_ids, edge_types=s.edge_types,
                ) for s in steps],
                context=await chunks_out(evidence, detok),
                answer=answer,
                trace_id=request.trace_id,
            )
        except Exception:
            RPC_COUNTER.labels("Reason", "error").inc()
            log().exception("Reason failed")
            await context.abort(grpc.StatusCode.INTERNAL, "reasoning failed")


    async def ReasonStream(self, request, context):
        """Reason with the answer streamed: trace + evidence first, then text."""
        tid = await check_tenant(request.tenant, context)
        try:
            t0 = time.perf_counter()
            steps, evidence = await self.engine.gather(
                tid, request.query,
                max_hops=request.max_hops or 3,
                file_id=request.file_id or None,
                include_superseded=request.include_superseded,
            )
            t1 = time.perf_counter()
            detok = await self.detok(tid, evidence)
            yield reasoning_pb2.ReasoningEvent(
                steps=[reasoning_pb2.ReasoningStep(
                    hop=s.hop, description=s.description,
                    node_ids=s.node_ids, edge_types=s.edge_types,
                ) for s in steps],
                context=await chunks_out(evidence, detok),
                trace_id=request.trace_id,
            )
            first = None
            pieces = self.engine.synthesis_stream(request.query, steps, evidence)
            async for piece in (detok.stream(pieces) if detok else _plain(pieces)):
                if first is None:
                    first = time.perf_counter()
                yield reasoning_pb2.ReasoningEvent(text=piece)
            done = time.perf_counter()
            log().info("ReasonStream timing gather_ms=%.0f first_token_ms=%.0f answer_ms=%.0f evidence=%d",
                       (t1 - t0) * 1000, ((first or done) - t1) * 1000, (done - t1) * 1000, len(evidence))
            RPC_COUNTER.labels("ReasonStream", "ok").inc()
            yield reasoning_pb2.ReasoningEvent(is_final=True, trace_id=request.trace_id)
        except Exception:
            RPC_COUNTER.labels("ReasonStream", "error").inc()
            log().exception("ReasonStream failed")
            await context.abort(grpc.StatusCode.INTERNAL, "reasoning failed")


class DraftingService(_Detok, drafting_pb2_grpc.DraftingServiceServicer):
    def __init__(self, engine: DraftingEngine,
                 make_detok: Optional[Callable[[str], Detokenizer]] = None) -> None:
        super().__init__(make_detok)
        self.engine = engine

    async def DraftDocument(self, request, context):
        tid = await check_tenant(request.tenant, context)
        doc_type = _DOCTYPE_TO_KEY.get(request.doc_type, "correspondence")
        try:
            stream, citations, warnings = await self.engine.draft(
                tid, doc_type, request.instructions,
                file_id=request.file_id or None,
                template_id=request.template_id or None,
                context_query=request.context_query or None,
                opposing_party=request.opposing_party,
            )
            detok = await self.detok(tid, citations)
            async for token in (detok.stream(stream) if detok else stream):
                yield drafting_pb2.DraftChunk(text=token, is_final=False)
            final = drafting_pb2.DraftChunk(is_final=True, draft_id=str(uuid.uuid4()),
                                            warnings=warnings)
            for c in citations:
                final.citations.append(chunk_to_proto(c).provenance)
            RPC_COUNTER.labels("DraftDocument", "ok").inc()
            yield final
        except Exception:
            RPC_COUNTER.labels("DraftDocument", "error").inc()
            log().exception("DraftDocument failed")
            await context.abort(grpc.StatusCode.INTERNAL, "drafting failed")


class IngestionService(ingestion_pb2_grpc.IngestionServiceServicer):
    def __init__(self, ingestor: TenantIngestor, firm_queue: FirmIngestQueue, cfg: Config) -> None:
        self.ingestor = ingestor
        self.firm_queue = firm_queue
        self.cfg = cfg

    async def IngestDocument(self, request, context):
        tid = await check_tenant(request.tenant, context)
        # Queue-based path (async, decoupled from the upload): enqueue then tail
        # the job's status so the caller *may* watch progress but the actual
        # parsing/embedding runs in a background worker and survives disconnect.
        if self.cfg.enable_firm_ingestion:
            try:
                async for status in self._ingest_async(tid, request):
                    yield status
                RPC_COUNTER.labels("IngestDocument", "ok").inc()
            except Exception as exc:
                RPC_COUNTER.labels("IngestDocument", "error").inc()
                log().exception("IngestDocument (async) failed")
                yield ingestion_pb2.IngestStatus(
                    stage=ingestion_pb2.INGEST_STAGE_FAILED,
                    message="ingestion failed", error=str(exc), done=True,
                )
            return

        # Legacy inline path (flag off): run synchronously in the RPC.
        try:
            async for stage, message, pct in self.ingestor.ingest(
                tid, request.archive_id, request.object_key,
                request.filename, request.mime_type, request.file_id or None,
            ):
                yield ingestion_pb2.IngestStatus(
                    stage=_STAGE_TO_PROTO.get(stage, ingestion_pb2.INGEST_STAGE_UNSPECIFIED),
                    message=message, progress_pct=pct, done=(stage == "DONE"),
                )
            RPC_COUNTER.labels("IngestDocument", "ok").inc()
        except Exception as exc:
            RPC_COUNTER.labels("IngestDocument", "error").inc()
            log().exception("IngestDocument failed")
            yield ingestion_pb2.IngestStatus(
                stage=ingestion_pb2.INGEST_STAGE_FAILED,
                message="ingestion failed", error=str(exc), done=True,
            )

    async def _ingest_async(self, tid, request):
        await self.firm_queue.enqueue(IngestJob(
            tenant_id=tid, archive_id=request.archive_id,
            object_key=request.object_key, filename=request.filename,
            mime_type=request.mime_type, file_id=request.file_id or None,
            trace_id=request.trace_id or "",
        ))
        yield ingestion_pb2.IngestStatus(
            stage=ingestion_pb2.INGEST_STAGE_FETCHING,
            message="queued for async ingestion", progress_pct=0, done=False,
        )
        last = None
        for _ in range(600):  # tail up to ~5min; the worker continues regardless
            await asyncio.sleep(0.5)
            status = await self.firm_queue.get_status(request.archive_id)
            if not status or status == last:
                continue
            last = status
            failed = status["stage"] == "FAILED"
            yield ingestion_pb2.IngestStatus(
                stage=(ingestion_pb2.INGEST_STAGE_FAILED if failed
                       else _STAGE_TO_PROTO.get(status["stage"], ingestion_pb2.INGEST_STAGE_UNSPECIFIED)),
                message=status["message"], progress_pct=status["progress_pct"],
                done=status["done"], error=status.get("error", ""),
            )
            if status["done"]:
                return

    async def EraseSubject(self, request, context):
        tid = await check_tenant(request.tenant, context)
        try:
            nodes, vectors = await self.ingestor.erase_subject(
                tid, request.subject_type, request.subject_id, list(request.archive_ids),
            )
            RPC_COUNTER.labels("EraseSubject", "ok").inc()
            return ingestion_pb2.EraseSubjectReport(
                graph_nodes_deleted=nodes, vector_rows_deleted=vectors,
            )
        except Exception:
            RPC_COUNTER.labels("EraseSubject", "error").inc()
            log().exception("EraseSubject failed")
            await context.abort(grpc.StatusCode.INTERNAL, "erasure cascade failed")


def config_warnings(cfg: Config, embedder_name: str) -> list[str]:
    """Settings that are fine for a demo and wrong for real users."""
    if cfg.env != "prod":
        return []
    out = []
    if cfg.ingest_offline_samples:
        out.append("INGEST_OFFLINE_SAMPLES is on: public law is a few built-in sample excerpts")
    if embedder_name.startswith("hash"):
        out.append("no embedding model installed (run services/ai/scripts/prepare_bge_m3.py): "
                   "search matches hashed words, not meaning")
    if not os.path.exists(os.path.join(cfg.ner_dir, "model.onnx")):
        out.append("no name-detection model (run services/ai/scripts/prepare_ner.py): names "
                   "that are not recorded parties are not redacted")
    if not cfg.pii_vault_key:
        out.append("PII_VAULT_KEY is not set: firm documents are refused, since they cannot be "
                   "redacted before indexing")
    return out


# --- assembly -----------------------------------------------------------------

class App:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.pool = None
        self.graph = None
        self.scheduler = None
        self.firm_queue = None
        self.auto_update = None
        self.recordings = None
        self.server = None
        self.warnings: list[str] = []

    async def build_server(self) -> grpc.aio.Server:
        self.pool = await dbx.init_pool(self.cfg.database_url)
        self.graph = Graph(self.cfg)
        await self.graph.ensure_indexes()

        embedder = make_embedder(self.cfg)
        llm = make_llm(self.cfg)
        retriever = RetrievalOrchestrator(self.pool, self.graph, embedder, llm, self.cfg)
        reasoner = ReasoningEngine(self.pool, self.graph, retriever, llm, self.cfg)
        drafter = DraftingEngine(self.pool, retriever, llm, self.cfg)
        # One lazily-built speech-to-text model shared by archive ingestion and
        # the meeting-recording worker.
        transcriber = LazyTranscriber(self.cfg)
        ingestor = TenantIngestor(self.pool, self.graph, embedder, self.cfg, transcriber=transcriber)

        pipeline = IngestionPipeline(self.pool, self.graph, embedder, self.cfg)
        # Recompute the public judge profile after each corpus pass (Task 4).
        post_run = None
        if self.cfg.enable_judge_reasoning:
            profiler = JudgeProfiler(self.pool, self.graph, self.cfg)
            post_run = profiler.recompute
        self.scheduler = IngestionScheduler(pipeline, self.cfg, post_run=post_run)
        self.firm_queue = FirmIngestQueue(ingestor, self.cfg)
        self.auto_update = AutoUpdateWatcher(self.pool, pipeline, self.cfg)
        self.recordings = RecordingProcessor(self.pool, self.cfg, transcriber=transcriber)

        self.warnings = config_warnings(self.cfg, embedder.name)
        try:
            stale = await stale_vector_count(self.pool, embedder.name)
            if stale:
                self.warnings.append(f"{stale} chunk(s) were embedded by another model; "
                                     "search quality suffers until `python -m app.reembed` is run")
        except Exception:
            log().exception("could not check embedding models")
        for warning in self.warnings:
            log().warning("configuration: %s", warning)

        server = grpc.aio.server()
        master = load_master_key(self.cfg.pii_vault_key) if self.cfg.pii_vault_key else None
        pool = self.pool
        make_detok = (lambda tid: Detokenizer(pool, master, tid)) if master else None
        retrieval_pb2_grpc.add_RetrievalServiceServicer_to_server(
            RetrievalService(retriever, make_detok), server)
        reasoning_pb2_grpc.add_ReasoningServiceServicer_to_server(
            ReasoningService(reasoner, make_detok), server)
        drafting_pb2_grpc.add_DraftingServiceServicer_to_server(
            DraftingService(drafter, make_detok), server)
        ingestion_pb2_grpc.add_IngestionServiceServicer_to_server(
            IngestionService(ingestor, self.firm_queue, self.cfg), server)

        addr = f"[::]:{self.cfg.grpc_port}"
        if self.cfg.mtls_disabled:
            log().warning("MTLS_DISABLED=true — serving plaintext gRPC (tests/dev only)")
            server.add_insecure_port(addr)
        else:
            ca = Path(self.cfg.mtls_ca_cert).read_bytes()
            cert = Path(self.cfg.mtls_server_cert).read_bytes()
            key = Path(self.cfg.mtls_server_key).read_bytes()
            creds = grpc.ssl_server_credentials(
                [(key, cert)], root_certificates=ca, require_client_auth=True,
            )
            server.add_secure_port(addr, creds)
        self.server = server
        return server

    async def health_app(self) -> web.Application:
        async def healthz(_request):
            try:
                async with self.pool.acquire() as conn:
                    await conn.fetchval("SELECT 1")
                return web.json_response({"status": "ok", "warnings": self.warnings})
            except Exception as exc:
                return web.json_response({"status": "degraded", "error": str(exc)}, status=503)

        async def metrics(_request):
            return web.Response(body=generate_latest(), content_type=CONTENT_TYPE_LATEST.split(";")[0])

        app = web.Application()
        app.router.add_get("/healthz", healthz)
        app.router.add_get("/metrics", metrics)
        return app


async def serve() -> None:
    cfg = load()
    log_init(cfg.env)
    app = App(cfg)
    server = await app.build_server()
    await server.start()
    log().info("AI service listening on :%d (mTLS %s)", cfg.grpc_port,
               "disabled" if cfg.mtls_disabled else "enabled")

    runner = web.AppRunner(await app.health_app())
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", cfg.health_port)
    await site.start()

    await app.scheduler.start()
    if cfg.enable_firm_ingestion:
        await app.firm_queue.start()
    else:
        log().info("ENABLE_FIRM_INGESTION=false — firm ingestion queue not started")
    if cfg.enable_auto_update:
        await app.auto_update.start()
    else:
        log().info("ENABLE_AUTO_UPDATE=false — auto-update watcher not started")
    await app.recordings.start()
    try:
        await server.wait_for_termination()
    finally:
        await app.recordings.stop()
        if cfg.enable_auto_update:
            await app.auto_update.stop()
        if cfg.enable_firm_ingestion:
            await app.firm_queue.stop()
        await app.scheduler.stop()
        await app.graph.close()
        await app.pool.close()


if __name__ == "__main__":
    asyncio.run(serve())
