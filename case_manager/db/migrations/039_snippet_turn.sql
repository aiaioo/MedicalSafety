-- A snippet cut while its page's view was turned (to read sideways print) is stored turned the same
-- way, so that it is upright. `turn` is that turn, clockwise in degrees, kept so the image stays so
-- when it is re-rendered. Existing snippets are not turned. Apply after
-- 038_annexure_list_of_documents_default_on.sql:
--
--   psql case_manager -f db/migrations/039_snippet_turn.sql

BEGIN;

ALTER TABLE snippets
    ADD COLUMN turn SMALLINT NOT NULL DEFAULT 0 CHECK (turn IN (0, 90, 270));

COMMIT;
