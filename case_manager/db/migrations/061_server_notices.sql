-- Notices about the server that go to the administrators (os_support_notice.py): one row per notice sent, so that each goes
-- out once, across restarts of the application.
--
--   psql case_manager -f db/migrations/061_server_notices.sql

BEGIN;

CREATE TABLE server_notices (
    notice_key  TEXT PRIMARY KEY,
    sent_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

COMMIT;
