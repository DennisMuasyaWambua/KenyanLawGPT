-- Stored search vector for firm documents (see public/0008_fts_column.sql).
ALTER TABLE archive_chunks ADD COLUMN IF NOT EXISTS search_tsv tsvector
    GENERATED ALWAYS AS (to_tsvector('english', chunk_text)) STORED;
CREATE INDEX IF NOT EXISTS archive_chunks_search_tsv ON archive_chunks USING gin (search_tsv);
DROP INDEX IF EXISTS archive_chunks_fts;
