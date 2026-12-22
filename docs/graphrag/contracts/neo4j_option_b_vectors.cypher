// OPTION B ONLY — vectors in Neo4j instead of Postgres. Not the recommendation
// (see PHASE1.md §4), kept so the choice is ready if made. Needs Neo4j ≥ 2026.06
// (SEARCH arrived in 2026.01; IN inside its WHERE filter in 2026.06) and every
// query must start with CYPHER 25. Verified on 2026.11.0-community, 2026-12-22:
// parameters work inside the filter, an empty matter list returns 0 rows, and a
// LIMIT 1 search still finds the caller's firm when another firm has a closer
// vector (the filter is applied inside the index, before top-k).

// Public provisions: filterable by type and currency. Filter properties must be
// scalar (string, number, boolean, temporal); lists are treated as null.
CREATE VECTOR INDEX provision_embedding IF NOT EXISTS
FOR (p:Provision) ON p.embedding
WITH [p.doc_type, p.is_current]
OPTIONS { indexConfig: { `vector.dimensions`: 1024, `vector.similarity_function`: 'cosine' } };

// Private chunks: filterable by firm and matter. A document-level ACL
// (restricted documents, per-user shares) CANNOT be expressed here: SEARCH filters
// only scalar properties of the indexed node, so such checks would become a
// post-filter. One reason Option A keeps private vectors in Postgres.
CREATE VECTOR INDEX case_chunk_embedding IF NOT EXISTS
FOR (c:CaseChunk) ON c.embedding
WITH [c.tenant_id, c.matter_id, c.is_privileged]
OPTIONS { indexConfig: { `vector.dimensions`: 1024, `vector.similarity_function`: 'cosine' } };

// The only allowed private query shape: firm + authorised matters inside SEARCH.
// CYPHER 25
// MATCH (c:CaseChunk)
//   SEARCH c IN (
//     VECTOR INDEX case_chunk_embedding
//     FOR $query_vector
//     WHERE c.tenant_id = $tenant_id AND c.matter_id IN $authorized_matter_ids
//     LIMIT $k
//   ) SCORE AS score
// RETURN c.chunk_id, c.matter_id, score

// Full-text indexes can NOT be filtered inside SEARCH (error 42N14: "WHERE cannot
// be used together with 'FULLTEXT INDEX'"). Private keyword search in Neo4j would
// rank all firms' chunks before filtering, so it stays in Postgres either way.
