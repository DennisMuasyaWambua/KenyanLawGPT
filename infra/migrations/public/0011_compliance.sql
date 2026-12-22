-- Phase 2 (approved 2026-12-22): dual-layer Graph RAG data contract.
-- Platform-level DPA 2019 accountability: append-only audit, breach register.

-- Shared guard for every append-only table, public or per-firm.
CREATE OR REPLACE FUNCTION public.forbid_mutation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'append-only table %: % is not allowed', TG_TABLE_NAME, TG_OP
        USING ERRCODE = 'insufficient_privilege';
END $$;

-- The existing request audit log becomes append-only. Reads stay scoped by the
-- RLS policies from 0001/0005. Nothing in the gateway or AI service updates or
-- deletes audit rows today (checked), so this changes no behaviour.
DROP TRIGGER IF EXISTS audit_log_append_only ON audit_log;
CREATE TRIGGER audit_log_append_only
    BEFORE UPDATE OR DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION public.forbid_mutation();
DROP TRIGGER IF EXISTS audit_log_no_truncate ON audit_log;
CREATE TRIGGER audit_log_no_truncate
    BEFORE TRUNCATE ON audit_log
    FOR EACH STATEMENT EXECUTE FUNCTION public.forbid_mutation();
REVOKE UPDATE, DELETE, TRUNCATE ON audit_log FROM wakili_app;

-- Breach register. The firm is the data controller and Advocatus its processor:
-- the processor tells each affected firm without delay, and the controller
-- notifies the Data Commissioner within 72 hours of becoming aware (DPA s.43).
-- Wording of the duties to be confirmed by counsel.
CREATE TABLE IF NOT EXISTS breach_incidents (
    id                     uuid PRIMARY KEY,
    detected_at            timestamptz NOT NULL,
    reported_by            text NOT NULL,
    summary                text NOT NULL,
    data_categories        text[] NOT NULL DEFAULT '{}',
    affected_tenant_ids    uuid[] NOT NULL DEFAULT '{}',
    est_subjects_affected  int,
    severity               text NOT NULL CHECK (severity IN ('low', 'medium', 'high', 'critical')),
    status                 text NOT NULL DEFAULT 'open'
                           CHECK (status IN ('open', 'contained', 'notified', 'closed')),
    controllers_notified_at timestamptz,
    odpc_notified_at       timestamptz,
    odpc_reference         text NOT NULL DEFAULT '',
    created_at             timestamptz NOT NULL DEFAULT now()
);

-- What happened, when, by whom: never edited, only appended.
CREATE TABLE IF NOT EXISTS breach_incident_events (
    id          bigserial PRIMARY KEY,
    incident_id uuid NOT NULL REFERENCES breach_incidents(id),
    at          timestamptz NOT NULL DEFAULT now(),
    actor       text NOT NULL,
    action      text NOT NULL,   -- detected | contained | controller_notified | odpc_notified | note
    note        text NOT NULL DEFAULT ''
);
DROP TRIGGER IF EXISTS breach_incident_events_append_only ON breach_incident_events;
CREATE TRIGGER breach_incident_events_append_only
    BEFORE UPDATE OR DELETE ON breach_incident_events
    FOR EACH ROW EXECUTE FUNCTION public.forbid_mutation();

-- The 72-hour clock, computed (a stored generated column can't use timestamptz
-- arithmetic, which Postgres treats as timezone-dependent).
CREATE OR REPLACE VIEW breach_incident_deadlines AS
SELECT id, detected_at,
       detected_at + interval '72 hours'                    AS odpc_deadline,
       odpc_notified_at,
       odpc_notified_at IS NULL AND now() > detected_at + interval '72 hours' AS overdue
  FROM breach_incidents;

-- Platform admins only (no tenant role reads incidents directly).
GRANT SELECT, INSERT, UPDATE ON breach_incidents TO wakili_app;
GRANT SELECT, INSERT ON breach_incident_events TO wakili_app;
GRANT USAGE, SELECT ON SEQUENCE breach_incident_events_id_seq TO wakili_app;
GRANT SELECT ON breach_incident_deadlines TO wakili_app;
