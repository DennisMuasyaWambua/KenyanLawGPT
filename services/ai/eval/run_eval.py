"""Graph RAG against plain vector search on 20 multi-hop questions about the Constitution.

    python eval/run_eval.py                # needs the Constitution loaded (app.akn.constitution)

It measures retrieval only: were the Articles needed to answer the question put
in front of the model? It does not judge the wording of answers. The expected
Articles were chosen from the text before any run and are not reviewed by an
advocate. Run it on a database holding the Constitution and nothing else public,
or other documents will compete for places.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[1] / "gen")]

from app import db as dbx                                   # noqa: E402
from app.config import load                                 # noqa: E402
from app.embeddings import make_embedder                    # noqa: E402
from app.graph import Graph                                 # noqa: E402
from app.llm import MockProvider                            # noqa: E402
from app.retrieval import RetrievalOrchestrator             # noqa: E402

QUESTIONS = Path(__file__).with_name("constitution_multihop_20.json")
FIRM = "00000000-0000-4000-8000-000000000001"       # no firm documents take part
K = 8


def covered(e_ids: list[str], article: int) -> bool:
    unit = f"art_{article}"
    return any(e == unit or e.startswith(unit + "__") for e in e_ids)


async def main() -> None:
    cfg = load()
    pool = await dbx.init_pool(cfg.database_url)
    graph = Graph(cfg)
    embedder = make_embedder(cfg)
    retriever = RetrievalOrchestrator(pool, graph, embedder, MockProvider(), cfg)
    retriever.knowledge_base = None

    async def vector(q: str, k: int):
        [qvec] = await embedder.embed([q], input_type="query")
        rows = await dbx.search_public_chunks(pool, qvec, k, False)
        return [(json.loads(r["metadata"]).get("e_id", ""), r["chunk_text"]) for r in rows]

    async def pipeline(q: str, expand: bool):
        # The pipeline without its firm side: no schema is needed for public questions.
        async def nothing(*_):
            return []
        dbx.search_tenant_chunks = dbx.search_tenant_chunks_lexical = nothing
        original = retriever.expander.public
        if not expand:
            async def unchanged(chunks, *_):
                return chunks, []
            retriever.expander.public = unchanged
        try:
            chunks, _ = await retriever.retrieve(FIRM, q, top_k=K)
        finally:
            retriever.expander.public = original
        # A whole Article given by the graph counts for each of its parts.
        return [(c.metadata.get("e_id", "").split("__")[0] if "\n" in c.text else c.metadata.get("e_id", ""),
                 c.text) for c in chunks]

    modes = {
        f"vector, k={K}": lambda q: vector(q, K),
        f"vector, k={K + 3}": lambda q: vector(q, K + 3),     # as many passages as graph RAG
        "hybrid, no graph": lambda q: pipeline(q, False),
        "graph RAG": lambda q: pipeline(q, True),
    }
    questions = json.loads(QUESTIONS.read_text())
    results = {name: {"found": 0, "complete": 0, "chars": 0, "missed": []} for name in modes}
    for n, item in enumerate(questions, 1):
        for name, run in modes.items():
            got = await run(item["q"])
            missed = [a for a in item["articles"] if not covered([e for e, _ in got], a)]
            r = results[name]
            r["found"] += len(item["articles"]) - len(missed)
            r["complete"] += not missed
            r["chars"] += sum(len(t) for _, t in got)
            if missed:
                r["missed"].append(f"Q{n}: {', '.join(map(str, missed))}")
    needed = sum(len(i["articles"]) for i in questions)
    print(f"embedder: {embedder.name}; {len(questions)} questions, {needed} Articles needed\n")
    print(f"{'mode':20} {'Articles found':>16} {'questions complete':>20} {'context chars':>15}")
    for name, r in results.items():
        print(f"{name:20} {r['found']:>9}/{needed:<6} {r['complete']:>13}/{len(questions):<6} "
              f"{r['chars'] // len(questions):>15}")
    print()
    for name, r in results.items():
        print(f"{name} missed: {'; '.join(r['missed']) or 'none'}")
    await graph.close()
    await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
