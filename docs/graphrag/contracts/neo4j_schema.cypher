// PROPOSED — Phase 1 graph contract for Neo4j 2026.11 Community (target upgrade
// from 5.x). Tested against neo4j:2026.11.0-community on 2026-12-22.
//
// Community Edition supports UNIQUE constraints (single and composite) but NOT
// property existence, property type or key constraints (verified: error 51N27).
// Required properties are therefore enforced by (1) the Pydantic write contracts
// in services/ai/app/contracts.py, (2) the builder-only write path
// (TenantScopedGraphQuery), and (3) services/ai/app/rag/integrity.cypher, run nightly
// and in CI, every query of which must return 0.
//
// Labels are ADDED to existing nodes, not renamed, so current queries keep
// working: (:Public:Statute) gains :LegalDocument:Act, (:File) gains :Matter,
// (:Archive) gains :CaseDocument. Old labels are dropped once code moves over.
//
// No embeddings live in Neo4j under the recommended design (Option A): vectors
// and keyword indexes stay in Postgres. See neo4j_option_b_vectors.cypher.

// ---------------------------------------------------------------- public layer
// Every public node: :Public, is_public = true, and NO tenant_id property.

CREATE CONSTRAINT legal_document_akn_uri IF NOT EXISTS
FOR (d:LegalDocument) REQUIRE d.akn_uri IS UNIQUE;          // expression URI

CREATE CONSTRAINT legal_document_mnc IF NOT EXISTS
FOR (d:LegalDocument) REQUIRE d.mnc IS UNIQUE;              // judgments only; NULLs ignored

CREATE CONSTRAINT provision_identity IF NOT EXISTS
FOR (p:Provision) REQUIRE (p.akn_uri, p.eId) IS UNIQUE;

CREATE CONSTRAINT civic_topic_slug IF NOT EXISTS
FOR (t:CivicTopic) REQUIRE t.slug IS UNIQUE;

CREATE CONSTRAINT institution_slug IF NOT EXISTS
FOR (i:Institution) REQUIRE i.slug IS UNIQUE;

CREATE INDEX legal_document_work IF NOT EXISTS
FOR (d:LegalDocument) ON (d.work_uri, d.expression_date);   // "current version of this Act"

CREATE INDEX legal_document_type IF NOT EXISTS
FOR (d:LegalDocument) ON (d.doc_type);

CREATE INDEX provision_num IF NOT EXISTS
FOR (p:Provision) ON (p.num);

// ---------------------------------------------------------------- private layer
// Every private node: tenant_id (firm uuid), matter_id (file uuid) where it
// belongs to a matter, is_public = false. Identity is always (tenant_id, id):
// the same id in two firms is two different nodes.

CREATE CONSTRAINT matter_identity IF NOT EXISTS
FOR (m:Matter) REQUIRE (m.tenant_id, m.matter_id) IS UNIQUE;

CREATE CONSTRAINT case_document_identity IF NOT EXISTS
FOR (d:CaseDocument) REQUIRE (d.tenant_id, d.doc_id) IS UNIQUE;

// CaseChunk nodes are thin: ids and section_ref only. Text and embedding stay
// in the firm's Postgres schema. They exist so bridge edges can start at the
// exact passage that cites a law.
CREATE CONSTRAINT case_chunk_identity IF NOT EXISTS
FOR (c:CaseChunk) REQUIRE (c.tenant_id, c.chunk_id) IS UNIQUE;

CREATE CONSTRAINT case_event_identity IF NOT EXISTS
FOR (e:CaseEvent) REQUIRE (e.tenant_id, e.event_id) IS UNIQUE;

CREATE CONSTRAINT legal_issue_identity IF NOT EXISTS
FOR (i:LegalIssue) REQUIRE (i.tenant_id, i.issue_id) IS UNIQUE;

CREATE CONSTRAINT party_identity IF NOT EXISTS
FOR (p:Party) REQUIRE (p.tenant_id, p.party_token) IS UNIQUE;

CREATE CONSTRAINT advocate_identity IF NOT EXISTS
FOR (a:Advocate) REQUIRE (a.tenant_id, a.advocate_token) IS UNIQUE;

// Matter-scoped lookups (the Stage 2 expansion starts from authorised matters).
CREATE INDEX case_document_matter IF NOT EXISTS FOR (d:CaseDocument) ON (d.tenant_id, d.matter_id);
CREATE INDEX case_chunk_matter    IF NOT EXISTS FOR (c:CaseChunk)    ON (c.tenant_id, c.matter_id);
CREATE INDEX case_event_matter    IF NOT EXISTS FOR (e:CaseEvent)    ON (e.tenant_id, e.matter_id);
CREATE INDEX legal_issue_matter   IF NOT EXISTS FOR (i:LegalIssue)   ON (i.tenant_id, i.matter_id);

// ---------------------------------------------------------------- relationships
// Public structure / lifecycle (public -> public only):
//   (LegalDocument)-[:CONTAINS]->(Provision)-[:CONTAINS]->(Provision)
//   (LegalDocument)-[:SUPERSEDES]->(LegalDocument)      newer expression -> older
//   (LegalDocument|Provision)-[:AMENDS|REPEALS]->(LegalDocument|Provision)
//   (LegalDocument)-[:ENACTED_UNDER]->(LegalDocument|Provision)
//   (LegalDocument:Judgment)-[:INTERPRETS|CITES]->(Provision|LegalDocument)
//   (Provision)-[:ABOUT]->(CivicTopic) · (LegalDocument)-[:ISSUED_BY]->(Institution)
// Private structure (same tenant_id on both ends):
//   (Matter)-[:HAS_DOCUMENT]->(CaseDocument)-[:HAS_CHUNK]->(CaseChunk)
//   (Matter)-[:HAS_EVENT]->(CaseEvent) · (Matter)-[:HAS_ISSUE]->(LegalIssue)
//   (Matter)-[:INVOLVES_PARTY]->(Party)-[:REPRESENTED_BY]->(Advocate)
//   (CaseDocument)-[:MODIFIES_DEADLINE]->(CaseEvent)
//   (CaseChunk)-[:SUPPORTS_ISSUE]->(LegalIssue)
// Bridge (private -> public ONLY; never the reverse):
//   (Matter|CaseChunk|LegalIssue)-[:CITES_LAW|CHALLENGES_PROVISION|GOVERNED_BY|
//       LIKELY_GOVERNED_BY|AFFECTED_BY_BILL]->(Provision|LegalDocument)
// Bridge edges carry method ('regex'|'akn_link'|'llm'|'human'), confidence and
// verified_by_human, mirroring the law_links table in Postgres (the record).
