-- Which model made each vector ('' = made before this was recorded).
ALTER TABLE archive_chunks ADD COLUMN IF NOT EXISTS embedding_model text NOT NULL DEFAULT '';
-- Drafts can be edited, and keep the warnings raised while they were written.
ALTER TABLE drafts ADD COLUMN IF NOT EXISTS warnings jsonb NOT NULL DEFAULT '[]';
ALTER TABLE drafts ADD COLUMN IF NOT EXISTS updated_at timestamptz;
