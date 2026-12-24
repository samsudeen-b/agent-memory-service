-- pgvector is provisioned once by the database administrator.
ALTER TABLE memories
    ADD COLUMN embedding public.vector(384),
    ADD COLUMN embedding_model TEXT,
    ADD COLUMN embedding_revision TEXT,
    ADD CONSTRAINT memories_embedding_metadata CHECK (
        (embedding IS NULL AND embedding_model IS NULL AND embedding_revision IS NULL)
        OR (embedding IS NOT NULL AND embedding_model IS NOT NULL AND embedding_revision IS NOT NULL)
    );
