// Graph isolation invariants. Run nightly and in CI (Phase 4); EVERY query must
// return exactly one row with violations = 0. Each counts first, then labels the
// row: a grouped aggregate returns NO row on a clean graph, which a CI check could
// not tell apart from a query that never ran. They stand in for the
// existence/type constraints that Neo4j Community Edition does not offer.
// Parameters:
//   $private_labels = ['Matter','CaseDocument','CaseChunk','CaseEvent','LegalIssue',
//                      'Party','Advocate','File','Archive','Submission','Outcome',
//                      'PrecedentNote','Draft']
//   $bridge_types   = ['CITES_LAW','CHALLENGES_PROVISION','GOVERNED_BY',
//                      'LIKELY_GOVERNED_BY','AFFECTED_BY_BILL','CITES','SIMILAR_TO']
//   $private_props  = ['tenant_id','matter_id','party_token','advocate_token','doc_id_private']

// 1. A private node without a firm stamp.
MATCH (n) WHERE any(l IN labels(n) WHERE l IN $private_labels) AND n.tenant_id IS NULL
WITH count(n) AS violations
RETURN 'private node missing tenant_id' AS check, violations;

// 2. A node that is both public and private.
MATCH (n:Public) WHERE any(l IN labels(n) WHERE l IN $private_labels)
WITH count(n) AS violations
RETURN 'node labelled public and private' AS check, violations;

// 3. A public node carrying any firm property.
MATCH (n:Public) WHERE any(k IN keys(n) WHERE k IN $private_props)
WITH count(n) AS violations
RETURN 'public node with firm property' AS check, violations;

// 4. An edge from public law into firm data (the forbidden direction).
MATCH (p:Public)-[r]->(x) WHERE NOT x:Public
WITH count(r) AS violations
RETURN 'edge from public into private' AS check, violations;

// 5. An edge joining two different firms.
MATCH (a)-[r]->(b)
WHERE a.tenant_id IS NOT NULL AND b.tenant_id IS NOT NULL AND a.tenant_id <> b.tenant_id
WITH count(r) AS violations
RETURN 'edge across firms' AS check, violations;

// 6. A private -> public edge of a type that is not an allowed bridge.
MATCH (a)-[r]->(b:Public) WHERE a.tenant_id IS NOT NULL AND NOT type(r) IN $bridge_types
WITH count(r) AS violations
RETURN 'disallowed bridge type' AS check, violations;

// 7. A relationship carrying a tenant_id that differs from its start node.
MATCH (a)-[r]->() WHERE r.tenant_id IS NOT NULL AND r.tenant_id <> a.tenant_id
WITH count(r) AS violations
RETURN 'relationship stamp mismatch' AS check, violations;
