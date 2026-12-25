# Dual-Layer Legal Graph RAG — Phase 3: Retriever

Research, reasoning and drafting now go through these stages. The stack is unchanged (Go gateway,
Python gRPC service), so there are no new endpoints and no FastAPI.

## What was built

| Stage | Where | What it does |
|---|---|---|
| 1. Seed | `app/rag/exact.py`, existing search | Dense + keyword search (RRF), with provisions named in the question ("Article 47", "section 45 of the Employment Act") placed first. A section number with no Act named is ignored when more than three Acts have it. |
| 2. Expand | `app/rag/graph_sync.py`, `app/rag/expand.py` | Neo4j holds the public documents, provisions and their relationships. An Article or section found is given whole; later amendments and repeals are noted; up to three cross-references or interpreting judgments are added. Retrieved matter documents get the matter's next court date and deadline (dates only, team only). |
| 3. Rerank | not built | See below. |
| 4. Generate | `app/retrieval.py`, `app/rag/verify.py` | Direct answer in English or Kiswahili; case record facts kept apart from law; "as at" dates; "No matching authority found in indexed corpus." when no public source was retrieved. The app then checks the answer and appends what it found. |
| Audit | `app/rag/audit.py` | One `retrieval_events` row per prompt: user, feature, the matters they were allowed, chunk ids, a hash of the question, and whether a hosted model received it. No record, no prompt. |

Also: the firm's vector search keeps scanning when the access filter discards neighbours
(`hnsw.iterative_scan`), sources are fenced and the model is told not to follow instructions inside
them, and the loader now keeps a law's references to its own provisions.

## Limits

- **The answer check is mechanical.** It finds `[n]` numbers with no source, Articles, sections and
  case references that are in no source, repealed or amended sources, and poorly scanned
  documents. It cannot tell whether a supported reference says what the answer claims.
- **No judgments are loaded**, so there is nothing to interpret a provision; the path exists and is
  untested against real judgments.
- **One version per law.** A newer expression replaces the older one, so there are no
  `SUPERSEDES` edges between versions.
- **Reranking is not built.** A cross-encoder of BGE-M3's size would take about 25 s for 20 passages
  on the 4-core server (estimated from 1.3 s per passage measured for the embedder) and about 1 GB
  more memory. A smaller model or a larger server would change that.
- The separate migration-owner database role proposed in Phase 1 is not done.

## Deploying

After the Phase 2 steps: deploy, then run `docker compose exec ai python -m app.rag.graph_sync`.
The loaders (`app.akn.load`, `app.akn.constitution`, `app.akn.lawsafrica`) refresh the graph
themselves. Neo4j 5.26 is enough; no upgrade is needed.

## Tested (2026-12-25)

The AI suite against real Postgres (pgvector) and both Neo4j 5.26 and 2026.11, plus a trial on the
real Constitution with the hashing embedder. Not tried: a real language model's handling of the new
answer layout, the web interface, or the production server.
