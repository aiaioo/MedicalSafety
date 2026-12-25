-- Who created each report: like a document, a report may be deleted by its owner or by whoever created it. A report
-- made in a collaborator's workspace is owned by the collaborator, and its creator holds a direct "editor" role --
-- the only way such a role on a report comes about -- so that is who existing reports are taken to be by; the rest
-- were created by their owner.
--
--   psql case_manager -f db/migrations/065_report_creator.sql

BEGIN;

ALTER TABLE reports ADD COLUMN created_by BIGINT REFERENCES users(id) ON DELETE SET NULL;

UPDATE reports r SET created_by = COALESCE(
    (SELECT min(user_id) FROM user_reports WHERE report_id = r.id AND role = 'editor' HAVING count(*) = 1),
    (SELECT user_id FROM user_reports WHERE report_id = r.id AND role = 'owner' LIMIT 1));

COMMIT;
