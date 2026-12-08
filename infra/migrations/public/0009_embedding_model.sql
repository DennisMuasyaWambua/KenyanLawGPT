-- Which model made each vector ('' = made before this was recorded).
ALTER TABLE public_vectors ADD COLUMN IF NOT EXISTS embedding_model text NOT NULL DEFAULT '';
