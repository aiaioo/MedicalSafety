-- Whether each PDF has text ('text'), is only page pictures ('image') or has both kinds of page ('mixed'), shown
-- on the documents page. NULL until worked out: the files are encrypted, so only the running web app can, which
-- it does the first time the document is listed. Apply after 067_ai_user.sql:
--
--   psql case_manager -f db/migrations/068_document_text_kind.sql

ALTER TABLE documents ADD COLUMN text_kind TEXT CHECK (text_kind IN ('text', 'image', 'mixed'));
