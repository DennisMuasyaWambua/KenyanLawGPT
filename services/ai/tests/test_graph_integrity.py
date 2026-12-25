"""The isolation invariants hold on the graph, and each check catches a planted breach."""
from __future__ import annotations

import asyncio
import os

import pytest

from app.rag.integrity import queries, violations

pytestmark = pytest.mark.skipif(os.environ.get("WAKILI_INTEGRATION") != "1",
                                reason="integration suite: needs Postgres+Neo4j")

A, B = "{zz: 'integrity', tenant_id: 'firm-a'}", "{zz: 'integrity', tenant_id: 'firm-b'}"
PUBLIC = "(:Public {zz: 'integrity'})"
BREACHES = {
    "private node missing tenant_id": "CREATE (:File {zz: 'integrity'})",
    "node labelled public and private": "CREATE (:Public:File " + A + ")",
    "public node with firm property": "CREATE (:Public {zz: 'integrity', matter_id: 'm'})",
    "edge from public into private": f"CREATE {PUBLIC}-[:CITES]->(:File {A})",
    "edge across firms": f"CREATE (:File {A})-[:LINKED_TO]->(:File {B})",
    "disallowed bridge type": f"CREATE (:File {A})-[:AMENDS]->{PUBLIC}",
    "relationship stamp mismatch": f"CREATE (:File {A})-[:LINKED_TO {{tenant_id: 'firm-b'}}]->(:File {A})",
}


def run(statement: str | None) -> dict[str, int]:
    from app.config import load
    from app.graph import Graph

    async def go():
        graph = Graph(load())
        try:
            if statement:
                await graph._run_internal(statement, {})
            return await violations(graph)
        finally:
            if statement:
                await graph._run_internal("MATCH (n {zz: 'integrity'}) DETACH DELETE n", {})
            await graph.close()

    return asyncio.run(go())


def test_the_graph_has_no_violation():
    found = run(None)
    assert len(found) == len(queries()) == len(BREACHES)
    assert not any(found.values()), found


@pytest.mark.parametrize("check", BREACHES)
def test_a_planted_breach_is_caught(check):
    assert run(BREACHES[check])[check] >= 1
