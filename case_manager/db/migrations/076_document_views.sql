-- When each user last opened each document on the annotations page, so that the document drop-downs can offer the
-- recently viewed ones first. Apply after 075_admin_invitations.sql:
--
--   psql case_manager -f db/migrations/076_document_views.sql

CREATE TABLE IF NOT EXISTS document_views (
    user_id     BIGINT      NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    document_id TEXT        NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    viewed_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, document_id)
);
