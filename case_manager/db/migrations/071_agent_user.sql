-- Who may run the full analysis (several Claude agents working through a case): an administrator ticks "Agent user"
-- on the admin page. It counts only for an AI user. Off for everyone to start with. Apply after 070_allegations_by_ai.sql:
--
--   psql case_manager -f db/migrations/071_agent_user.sql

ALTER TABLE users ADD COLUMN agent_user BOOLEAN NOT NULL DEFAULT FALSE;
