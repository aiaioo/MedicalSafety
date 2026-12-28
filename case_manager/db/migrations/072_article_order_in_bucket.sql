-- The public page's cards can be dragged into order within a bucket, so each placement of an article has its own
-- position. Existing placements keep the order they are shown in now. Apply after 071_agent_user.sql:
--
--   psql case_manager -f db/migrations/072_article_order_in_bucket.sql

BEGIN;

ALTER TABLE article_sections ADD COLUMN position INTEGER NOT NULL DEFAULT 0;

UPDATE article_sections s SET position = o.n
FROM (
    SELECT asec.article_id, asec.section_id,
           row_number() OVER (PARTITION BY asec.section_id ORDER BY a.position, a.updated_at DESC) AS n
    FROM article_sections asec JOIN articles a ON a.id = asec.article_id
) o
WHERE s.article_id = o.article_id AND s.section_id = o.section_id;

COMMIT;
