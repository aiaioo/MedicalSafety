-- A lasting record of each full agentic analysis, for the admin page: who ran it, where it got to and what it took.
-- Numbers only, nothing from the case, and it stays when the analysis itself is deleted. Apply after
-- 072_article_order_in_bucket.sql:
--
--   psql case_manager -f db/migrations/073_ai_runs.sql

CREATE TABLE ai_runs (
    job_id     TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    state      TEXT NOT NULL,
    started_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    ended_at   TIMESTAMPTZ,  -- once done, failed or stopped
    stats      JSONB NOT NULL
);

CREATE INDEX ai_runs_started_idx ON ai_runs (started_at DESC);
