"""Graph isolation invariants (integrity.cypher). Every check must find nothing.

    python -m app.rag.integrity        # exits 1 on a violation; run it nightly
"""
from __future__ import annotations

import asyncio
import re
from pathlib import Path

PARAMS = {
    "private_labels": ["Matter", "CaseDocument", "CaseChunk", "CaseEvent", "LegalIssue", "Party",
                       "Advocate", "File", "Archive", "Submission", "Outcome", "PrecedentNote", "Draft"],
    "bridge_types": ["CITES_LAW", "CHALLENGES_PROVISION", "GOVERNED_BY", "LIKELY_GOVERNED_BY",
                     "AFFECTED_BY_BILL", "CITES", "SIMILAR_TO"],
    "private_props": ["tenant_id", "matter_id", "party_token", "advocate_token", "doc_id_private"],
}


def queries() -> list[str]:
    text = Path(__file__).with_name("integrity.cypher").read_text()
    code = "\n".join(line for line in text.splitlines() if not line.startswith("//"))
    return [q.strip() for q in re.split(r";\s*$", code, flags=re.M) if q.strip()]


async def violations(graph) -> dict[str, int]:
    """check name -> how many nodes or edges break it."""
    found = {}
    async with graph._driver.session() as session:
        for query in queries():
            record = await (await session.run(query, PARAMS)).single()
            found[record["check"]] = record["violations"]
    return found


async def main() -> int:
    from ..config import load
    from ..graph import Graph

    graph = Graph(load())
    try:
        found = await violations(graph)
    finally:
        await graph.close()
    for check, count in found.items():
        print(f"{'FAIL' if count else 'ok  '} {count:6d}  {check}")
    return 1 if any(found.values()) else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
