-- Store each chunk's search vector. Matching any word of a question touches many
-- rows, and re-parsing their text per query took seconds.
ALTER TABLE public_vectors ADD COLUMN IF NOT EXISTS search_tsv tsvector
    GENERATED ALWAYS AS (to_tsvector('english', chunk_text)) STORED;
CREATE INDEX IF NOT EXISTS public_vectors_search_tsv ON public_vectors USING gin (search_tsv);
DROP INDEX IF EXISTS public_vectors_fts;
