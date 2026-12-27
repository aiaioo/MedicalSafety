-- Who may use the AI features (OCR, and later Claude): an administrator ticks "AI user" on the admin page.
-- Off for everyone to start with. Apply after 066_document_pre_ocr.sql:
--
--   psql case_manager -f db/migrations/067_ai_user.sql

ALTER TABLE users ADD COLUMN ai_user BOOLEAN NOT NULL DEFAULT FALSE;
