-- Phase 2 (approved 2026-12-22): dual-layer Graph RAG data contract.
--
-- Public Kenyan-law corpus in Akoma Ntoso (AKN) terms: the Constitution, Acts,
-- Legal Notices, Bills, Gazettes and published judgments from new.kenyalaw.org.
-- Shared by every firm; written only by the ingestion pipeline; read-only on the
-- request path. Holds NO firm data and has no column that could point at a firm.

-- 1. AKN / FRBR metadata on the existing document table (one row per expression).
ALTER TABLE public_documents
    ADD COLUMN IF NOT EXISTS akn_work_uri       text,             -- /akn/ke/act/2010/constitution
    ADD COLUMN IF NOT EXISTS akn_expression_uri text,             -- /akn/ke/act/2010/constitution/eng@2010-09-03
    ADD COLUMN IF NOT EXISTS expression_date    date,             -- the @YYYY-MM-DD part
    ADD COLUMN IF NOT EXISTS consolidated_at    date,             -- "as at" date shown to users
    ADD COLUMN IF NOT EXISTS language           text NOT NULL DEFAULT 'eng',
    ADD COLUMN IF NOT EXISTS canonical_url      text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS mnc                text,             -- medium-neutral citation (judgments)
    ADD COLUMN IF NOT EXISTS court_division     text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS court_class        text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS case_number_string text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS filing_year        int,
    ADD COLUMN IF NOT EXISTS case_type          text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS case_action        text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS areas_of_law       text[] NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS counties           text[] NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS judges             text[] NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS advocates          text[] NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS flags              text[] NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS source_format      text NOT NULL DEFAULT 'html',
    ADD COLUMN IF NOT EXISTS fetched_at         timestamptz;

ALTER TABLE public_documents DROP CONSTRAINT IF EXISTS public_documents_source_format_check;
ALTER TABLE public_documents ADD CONSTRAINT public_documents_source_format_check
    CHECK (source_format IN ('akn_xml', 'html', 'pdf', 'sample'));

-- Samples written by INGEST_OFFLINE_SAMPLES must never pass for real law. Every
-- sample in crawlers.py uses the old http://kenyalaw.org domain or the bare LSK
-- home page; live crawls use new.kenyalaw.org and LSK resource pages.
UPDATE public_documents SET source_format = 'sample'
 WHERE akn_expression_uri IS NULL
   AND (source_url LIKE 'http://kenyalaw.org/%' OR source_url = 'https://lsk.or.ke/');

CREATE UNIQUE INDEX IF NOT EXISTS public_documents_expression_uri
    ON public_documents (akn_expression_uri) WHERE akn_expression_uri IS NOT NULL;
CREATE INDEX IF NOT EXISTS public_documents_work_uri
    ON public_documents (akn_work_uri, expression_date DESC);
CREATE UNIQUE INDEX IF NOT EXISTS public_documents_mnc
    ON public_documents (mnc) WHERE mnc IS NOT NULL;

-- 2. Provisions: the retrieval unit. Split by legal hierarchy (AKN eId), never by
--    a fixed token count. Judgments use kind='paragraph' with their own numbering.
CREATE TABLE IF NOT EXISTS public_provisions (
    id              bigserial PRIMARY KEY,
    doc_id          text NOT NULL REFERENCES public_documents(doc_id)
                    ON UPDATE CASCADE ON DELETE CASCADE,
    akn_uri         text NOT NULL,                 -- expression URI of the containing document
    e_id            text NOT NULL,                 -- e.g. chp_4__part_2__art_27__subsec_1
    parent_e_id     text,                          -- NULL at the top level
    kind            text NOT NULL CHECK (kind IN (
                        'preamble', 'chapter', 'part', 'division', 'article', 'section',
                        'subsection', 'paragraph', 'subparagraph', 'proviso', 'schedule', 'other')),
    num             text NOT NULL DEFAULT '',      -- "27", "(1)", "(a)"
    heading         text NOT NULL DEFAULT '',
    body            text NOT NULL DEFAULT '',      -- this provision's own text, children excluded
    ordinal         int  NOT NULL,                 -- position in document order
    expression_date date,
    embedding       vector(1024),
    embedding_model text NOT NULL DEFAULT '',
    search_tsv      tsvector GENERATED ALWAYS AS (
                        to_tsvector('english', num || ' ' || heading || ' ' || body)) STORED,
    UNIQUE (akn_uri, e_id)
);
CREATE INDEX IF NOT EXISTS public_provisions_doc_order ON public_provisions (doc_id, ordinal);
CREATE INDEX IF NOT EXISTS public_provisions_parent    ON public_provisions (akn_uri, parent_e_id);
CREATE INDEX IF NOT EXISTS public_provisions_tsv       ON public_provisions USING gin (search_tsv);
CREATE INDEX IF NOT EXISTS public_provisions_embedding ON public_provisions
    USING hnsw (embedding vector_cosine_ops);

-- 3. Exact identifiers ("Article 47", "Cap. 226", "Act No. 24 of 2019",
--    "[2016] KESC 15 (KLR)", "ELC No. 42 of 2024"), normalised by one shared
--    function in the extractor. Looked up deterministically so an exact citation is
--    never lost to embedding or BM25 noise.
CREATE TABLE IF NOT EXISTS public_citation_keys (
    citation_key text NOT NULL,   -- normalised: 'art:47', 'cap:226', 'act:2019/24', 'mnc:2016/kesc/15'
    doc_id       text NOT NULL REFERENCES public_documents(doc_id)
                 ON UPDATE CASCADE ON DELETE CASCADE,
    e_id         text NOT NULL DEFAULT '',   -- '' when the key names the whole document
    PRIMARY KEY (citation_key, doc_id, e_id)
);

-- 4. Deterministic legal edges, extracted BEFORE any LLM: AKN links, regex
--    citations, document metadata. Mirrored into Neo4j; Postgres is the record.
--    The target is a work URI so a citation to a law not yet ingested is kept.
CREATE TABLE IF NOT EXISTS public_legal_edges (
    id           bigserial PRIMARY KEY,
    src_doc_id   text NOT NULL REFERENCES public_documents(doc_id)
                 ON UPDATE CASCADE ON DELETE CASCADE,
    src_e_id     text NOT NULL DEFAULT '',
    rel_type     text NOT NULL CHECK (rel_type IN (
                     'CITES', 'AMENDS', 'REPEALS', 'SUPERSEDES', 'ENACTED_UNDER',
                     'INTERPRETS', 'OVERTURNS', 'DISTINGUISHES', 'FOLLOWS')),
    dst_work_uri text NOT NULL,
    dst_e_id     text NOT NULL DEFAULT '',
    method       text NOT NULL CHECK (method IN ('akn_link', 'regex', 'metadata', 'llm')),
    confidence   real NOT NULL DEFAULT 1.0 CHECK (confidence BETWEEN 0 AND 1),
    evidence     text NOT NULL DEFAULT '',   -- the matched span, for review
    created_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (src_doc_id, src_e_id, rel_type, dst_work_uri, dst_e_id)
);
CREATE INDEX IF NOT EXISTS public_legal_edges_dst ON public_legal_edges (dst_work_uri, dst_e_id);

-- 5. Polite, resumable crawl state (robots.txt, throttling, conditional GETs).
CREATE TABLE IF NOT EXISTS crawl_frontier (
    url           text PRIMARY KEY,
    source_type   text NOT NULL,
    status        text NOT NULL DEFAULT 'pending' CHECK (status IN (
                      'pending', 'fetched', 'parsed', 'failed', 'blocked_by_robots')),
    attempts      int  NOT NULL DEFAULT 0,
    http_status   int,
    etag          text NOT NULL DEFAULT '',
    last_modified text NOT NULL DEFAULT '',
    next_fetch_at timestamptz NOT NULL DEFAULT now(),
    last_error    text NOT NULL DEFAULT '',
    updated_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS crawl_frontier_due ON crawl_frontier (status, next_fetch_at);

GRANT SELECT, INSERT, UPDATE, DELETE
    ON public_provisions, public_citation_keys, public_legal_edges, crawl_frontier TO wakili_app;
GRANT USAGE, SELECT ON SEQUENCE public_provisions_id_seq, public_legal_edges_id_seq TO wakili_app;
-- Firm schemas (migrated as wakili_app) hold law_links with a foreign key into
-- the public corpus: the one allowed direction, private -> public.
GRANT REFERENCES ON public_documents TO wakili_app;
