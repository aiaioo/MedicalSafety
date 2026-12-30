-- How many pages each document's PDF has, so that it is opened and decrypted to count them only once: an annexure
-- needs the count of every document in it, each time it is shown. NULL until counted. A file never changes its number
-- of pages (OCR and rotation keep them; a split makes new documents). Apply after 073_ai_runs.sql:
--
--   psql case_manager -f db/migrations/074_document_page_count.sql

ALTER TABLE documents ADD COLUMN IF NOT EXISTS page_count INTEGER;
