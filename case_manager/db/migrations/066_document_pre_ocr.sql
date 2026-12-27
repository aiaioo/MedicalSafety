-- A document made searchable by OCR keeps the file it replaced (documents/<id>.preocr.pdf, encrypted like the
-- rest); this records that it has one. Apply after 065_report_creator.sql:
--
--   psql case_manager -f db/migrations/066_document_pre_ocr.sql

ALTER TABLE documents ADD COLUMN pre_ocr_original BOOLEAN NOT NULL DEFAULT FALSE;
