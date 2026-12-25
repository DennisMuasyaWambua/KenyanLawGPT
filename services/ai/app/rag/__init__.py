"""The staged Graph RAG retriever (Phase 3, docs/graphrag/PHASE3.md).

exact      Stage 1: provisions named in the question, beside dense and lexical search
graph_sync public law from Postgres into Neo4j
expand     Stage 2: what surrounds, cites and changes the provisions found
verify     Stage 4: checks on the finished answer
audit      which chunks went into which prompt
"""
