-- One row per question put to Claude in the AI workspace (/ai/): who asked, about which cause or case, and where the
-- job has got to. Everything with content (the question, the selection, notes, the answer) is in an encrypted file,
-- storage/<storage_owner>/ai/<id>.json, the folder of the workspace's owner. Apply after 068_document_text_kind.sql:
--
--   psql case_manager -f db/migrations/069_ai_jobs.sql

CREATE TABLE ai_jobs (
    id            TEXT PRIMARY KEY,
    user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,  -- who asked: the only one who sees it
    storage_owner TEXT NOT NULL,
    state         TEXT NOT NULL CHECK (state IN ('queued', 'running', 'waiting', 'paused', 'done', 'failed', 'stopped')),
    resume_at     TIMESTAMPTZ,  -- while 'paused'
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX ai_jobs_user_idx ON ai_jobs (user_id, created_at DESC);
