-- Allegations, evidence and "to prove" items that the AI workspace added, so that a person can tell and check them.
-- created_by stays the person who asked for them. ai_edited: the wording of one that was already there, rewritten by
-- the AI with the user's permission.
--
--   psql case_manager -f db/migrations/070_allegations_by_ai.sql

ALTER TABLE allegations ADD COLUMN IF NOT EXISTS by_ai BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE allegation_evidence ADD COLUMN IF NOT EXISTS by_ai BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE allegation_to_prove ADD COLUMN IF NOT EXISTS by_ai BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE allegations ADD COLUMN IF NOT EXISTS ai_edited BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE allegation_evidence ADD COLUMN IF NOT EXISTS ai_edited BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE allegation_to_prove ADD COLUMN IF NOT EXISTS ai_edited BOOLEAN NOT NULL DEFAULT FALSE;
