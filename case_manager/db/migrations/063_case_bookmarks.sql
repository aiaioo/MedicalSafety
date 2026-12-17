-- The case tracker's cases that a signed-in user has bookmarked. case_key is the tracker's (it is in the
-- case_progress database, so there is no foreign key to it); the court's records are public, so it is not encrypted.
CREATE TABLE case_bookmarks (
    user_id    BIGINT      NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    case_key   TEXT        NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, case_key)
);
