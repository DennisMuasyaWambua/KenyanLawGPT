-- Phase 2 (approved 2026-12-22): dual-layer Graph RAG data contract.
-- Runs once per firm schema with search_path = tenant_<id>, public.
--
-- Spec names map onto the tables the gateway already uses (no renames):
--   Matter = files · CaseDocument = archives · CaseChunk = archive_chunks
--   CaseEvent = court_dates + deadlines · consent = consent_log

-- 1. Matter-level access. Today research sees every non-restricted firm document,
--    whatever matters the user is on. The authorised matter list for retrieval is
--    built from this table (plus matters.view_all).
CREATE TABLE IF NOT EXISTS matter_members (
    file_id    uuid NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    user_id    uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    access     text NOT NULL DEFAULT 'member' CHECK (access IN ('lead', 'member', 'read_only')),
    granted_by uuid,
    granted_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz,                    -- revocation keeps the row for the audit trail
    PRIMARY KEY (file_id, user_id)
);
CREATE INDEX IF NOT EXISTS matter_members_active_user
    ON matter_members (user_id) WHERE revoked_at IS NULL;

INSERT INTO matter_members (file_id, user_id, access, granted_by)
SELECT f.id, f.assigned_to, 'lead', f.created_by
  FROM files f
 WHERE f.assigned_to IS NOT NULL
ON CONFLICT DO NOTHING;

ALTER TABLE files
    ADD COLUMN IF NOT EXISTS court_station     text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS sensitivity_level text NOT NULL DEFAULT 'standard';
ALTER TABLE files DROP CONSTRAINT IF EXISTS files_sensitivity_level_check;
ALTER TABLE files ADD CONSTRAINT files_sensitivity_level_check
    CHECK (sensitivity_level IN ('standard', 'confidential', 'highly_sensitive'));

-- 2. CaseDocument metadata, OCR and redaction state, DPA processing lineage.
ALTER TABLE archives
    ADD COLUMN IF NOT EXISTS category         text NOT NULL DEFAULT 'Other',
    ADD COLUMN IF NOT EXISTS is_privileged    boolean NOT NULL DEFAULT true,
    ADD COLUMN IF NOT EXISTS filed_date       date,
    ADD COLUMN IF NOT EXISTS content_sha256   text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS ocr_status       text NOT NULL DEFAULT 'not_needed',
    ADD COLUMN IF NOT EXISTS ocr_confidence   real,
    ADD COLUMN IF NOT EXISTS redaction_status text NOT NULL DEFAULT 'pending',
    ADD COLUMN IF NOT EXISTS lawful_basis     text,
    ADD COLUMN IF NOT EXISTS consent_ref      uuid REFERENCES consent_log(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS retention_until  date;
ALTER TABLE archives DROP CONSTRAINT IF EXISTS archives_category_check;
ALTER TABLE archives ADD CONSTRAINT archives_category_check CHECK (category IN (
    'Pleading', 'Affidavit', 'Submission', 'Evidence', 'CourtOrder',
    'Correspondence', 'Receipt', 'Other'));
ALTER TABLE archives DROP CONSTRAINT IF EXISTS archives_ocr_status_check;
ALTER TABLE archives ADD CONSTRAINT archives_ocr_status_check
    CHECK (ocr_status IN ('not_needed', 'pending', 'done', 'failed'));
ALTER TABLE archives DROP CONSTRAINT IF EXISTS archives_ocr_confidence_check;
ALTER TABLE archives ADD CONSTRAINT archives_ocr_confidence_check
    CHECK (ocr_confidence IS NULL OR ocr_confidence BETWEEN 0 AND 1);
ALTER TABLE archives DROP CONSTRAINT IF EXISTS archives_redaction_status_check;
ALTER TABLE archives ADD CONSTRAINT archives_redaction_status_check
    CHECK (redaction_status IN ('pending', 'done', 'failed'));
-- Grounds for processing (DPA s.30), plus processing to establish or defend legal
-- claims. List to be confirmed by counsel.
ALTER TABLE archives DROP CONSTRAINT IF EXISTS archives_lawful_basis_check;
ALTER TABLE archives ADD CONSTRAINT archives_lawful_basis_check CHECK (lawful_basis IS NULL OR lawful_basis IN (
    'consent', 'contract', 'legal_obligation', 'vital_interests', 'public_interest',
    'legitimate_interests', 'legal_claims'));

-- Per-page extraction quality: low-confidence OCR pages wait for a human.
CREATE TABLE IF NOT EXISTS archive_pages (
    archive_id     uuid NOT NULL REFERENCES archives(id) ON DELETE CASCADE,
    page_no        int  NOT NULL CHECK (page_no >= 1),
    extraction     text NOT NULL CHECK (extraction IN ('text_layer', 'ocr')),
    ocr_confidence real CHECK (ocr_confidence IS NULL OR ocr_confidence BETWEEN 0 AND 1),
    needs_review   boolean NOT NULL DEFAULT false,
    reviewed_by    uuid REFERENCES users(id) ON DELETE SET NULL,
    reviewed_at    timestamptz,
    PRIMARY KEY (archive_id, page_no)
);
CREATE INDEX IF NOT EXISTS archive_pages_review_queue
    ON archive_pages (archive_id) WHERE needs_review AND reviewed_at IS NULL;

-- 3. CaseChunk: after Phase 2, chunk_text holds REDACTED text (pseudonym tokens
--    in place of PII). Embeddings and every LLM prompt use only that text.
--    redaction_version = 0 marks legacy, unredacted rows still to be reprocessed.
ALTER TABLE archive_chunks
    ADD COLUMN IF NOT EXISTS section_ref       text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS page_from         int,
    ADD COLUMN IF NOT EXISTS page_to           int,
    ADD COLUMN IF NOT EXISTS redaction_version int NOT NULL DEFAULT 0;

-- 4. Pseudonym vault: token <-> real value, inside the firm's own schema. Values
--    are encrypted in the application (AES-GCM, key held outside the database);
--    the keyed hash gives the same token for the same value within this firm only.
CREATE TABLE IF NOT EXISTS pii_vault (
    token        text PRIMARY KEY,               -- e.g. [[PERSON_7f3a9c]]
    entity_type  text NOT NULL CHECK (entity_type IN (
                     'person', 'minor', 'national_id', 'passport', 'kra_pin', 'phone',
                     'email', 'address', 'bank_account', 'mpesa_ref', 'health',
                     'property_ref', 'other')),
    value_cipher bytea NOT NULL,
    value_hmac   bytea NOT NULL,
    key_version  int   NOT NULL DEFAULT 1,
    client_id    uuid REFERENCES clients(id) ON DELETE SET NULL,  -- data subject, when known
    created_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (entity_type, value_hmac)
);
-- Where each token appears, so erasure can find every chunk that mentions a subject.
CREATE TABLE IF NOT EXISTS pii_occurrences (
    token    text   NOT NULL REFERENCES pii_vault(token) ON DELETE CASCADE,
    chunk_id bigint NOT NULL REFERENCES archive_chunks(id) ON DELETE CASCADE,
    PRIMARY KEY (token, chunk_id)
);
CREATE INDEX IF NOT EXISTS pii_occurrences_chunk ON pii_occurrences (chunk_id);

-- 5. Parties and e-service details (Civil Procedure (Amendment) Rules 2020, per spec).
--    Real names stay here behind RBAC; the graph and prompts see party_token only.
CREATE TABLE IF NOT EXISTS matter_parties (
    id           uuid PRIMARY KEY,
    file_id      uuid NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    role         text NOT NULL CHECK (role IN (
                     'plaintiff', 'defendant', 'petitioner', 'respondent', 'applicant',
                     'appellant', 'interested_party', 'witness', 'other')),
    client_id    uuid REFERENCES clients(id) ON DELETE SET NULL,
    display_name text NOT NULL,
    party_token  text NOT NULL,
    is_minor     boolean NOT NULL DEFAULT false,
    created_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (file_id, party_token)
);
CREATE TABLE IF NOT EXISTS service_addresses (
    id             uuid PRIMARY KEY,
    party_id       uuid NOT NULL REFERENCES matter_parties(id) ON DELETE CASCADE,
    postal_address text NOT NULL DEFAULT '',
    email          text NOT NULL DEFAULT '',
    phone          text NOT NULL DEFAULT '',
    advocate_name  text NOT NULL DEFAULT '',   -- advocate on record, if represented
    advocate_firm  text NOT NULL DEFAULT '',
    verified_at    timestamptz,
    created_at     timestamptz NOT NULL DEFAULT now()
);

-- 6. Legal issues (LLM-extracted or human), with the chunks that support them.
CREATE TABLE IF NOT EXISTS legal_issues (
    id                uuid PRIMARY KEY,
    file_id           uuid NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    summary           text NOT NULL,
    confidence        real NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    source            text NOT NULL CHECK (source IN ('llm', 'human')),
    model             text NOT NULL DEFAULT '',
    verified_by_human boolean NOT NULL DEFAULT false,
    verified_by       uuid REFERENCES users(id) ON DELETE SET NULL,
    verified_at       timestamptz,
    created_at        timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT legal_issues_verified_consistent CHECK (verified_by_human = (verified_at IS NOT NULL))
);
CREATE TABLE IF NOT EXISTS legal_issue_evidence (
    issue_id uuid   NOT NULL REFERENCES legal_issues(id) ON DELETE CASCADE,
    chunk_id bigint NOT NULL REFERENCES archive_chunks(id) ON DELETE CASCADE,
    PRIMARY KEY (issue_id, chunk_id)
);

-- 7. Bridge links, private -> public only. The foreign key into the public corpus
--    makes the direction structural: public rows have no column that names a firm.
CREATE TABLE IF NOT EXISTS law_links (
    id            bigserial PRIMARY KEY,
    file_id       uuid NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    source_kind   text NOT NULL CHECK (source_kind IN ('matter', 'document', 'chunk', 'issue')),
    source_id     text NOT NULL,
    rel_type      text NOT NULL CHECK (rel_type IN (
                      'CITES_LAW', 'CHALLENGES_PROVISION', 'GOVERNED_BY', 'LIKELY_GOVERNED_BY',
                      'AFFECTED_BY_BILL', 'SUPPORTS_ISSUE')),
    target_doc_id text NOT NULL REFERENCES public.public_documents(doc_id) ON UPDATE CASCADE,
    target_e_id   text NOT NULL DEFAULT '',
    method        text NOT NULL CHECK (method IN ('regex', 'akn_link', 'llm', 'human')),
    confidence    real NOT NULL DEFAULT 1.0 CHECK (confidence BETWEEN 0 AND 1),
    verified_by   uuid REFERENCES users(id) ON DELETE SET NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_kind, source_id, rel_type, target_doc_id, target_e_id)
);
CREATE INDEX IF NOT EXISTS law_links_file   ON law_links (file_id);
CREATE INDEX IF NOT EXISTS law_links_target ON law_links (target_doc_id, target_e_id);

-- 8. Data-subject rights (access, portability, rectification, erasure ...).
CREATE TABLE IF NOT EXISTS data_subject_requests (
    id             uuid PRIMARY KEY,
    client_id      uuid REFERENCES clients(id) ON DELETE SET NULL,
    subject_ref    text NOT NULL,    -- keyed hash of the subject: survives erasure, names no one
    kind           text NOT NULL CHECK (kind IN (
                       'access', 'portability', 'rectification', 'erasure', 'objection', 'restriction')),
    status         text NOT NULL DEFAULT 'received'
                   CHECK (status IN ('received', 'in_progress', 'completed', 'refused')),
    refusal_reason text NOT NULL DEFAULT '',
    requested_at   timestamptz NOT NULL DEFAULT now(),
    due_at         timestamptz NOT NULL,
    completed_at   timestamptz,
    handled_by     uuid,
    report         jsonb NOT NULL DEFAULT '{}'   -- per store: rows, vectors, graph nodes, objects removed
);

-- 9. Retrieval audit: which chunks went into which prompt, under which filter.
--    Append-only. Holds ids and hashes, never document text or the question.
CREATE TABLE IF NOT EXISTS retrieval_events (
    id                  uuid PRIMARY KEY,
    trace_id            text NOT NULL DEFAULT '',
    user_id             uuid NOT NULL,
    feature             text NOT NULL CHECK (feature IN (
                            'research', 'reasoning', 'drafting', 'judge_insight', 'notes')),
    file_scope          uuid,
    authorized_file_ids uuid[] NOT NULL DEFAULT '{}',   -- the filter actually applied
    query_sha256        text NOT NULL,
    private_chunks      jsonb NOT NULL DEFAULT '[]',     -- [{"archive_id","chunk_id","file_id"}]
    public_refs         jsonb NOT NULL DEFAULT '[]',     -- [{"doc_id","e_id"}]
    llm_provider        text NOT NULL DEFAULT '',
    left_server         boolean NOT NULL DEFAULT false,  -- prompt sent to a hosted LLM
    created_at          timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS retrieval_events_time ON retrieval_events (created_at DESC);
DROP TRIGGER IF EXISTS retrieval_events_append_only ON retrieval_events;
CREATE TRIGGER retrieval_events_append_only
    BEFORE UPDATE OR DELETE ON retrieval_events
    FOR EACH ROW EXECUTE FUNCTION public.forbid_mutation();
