-- A site admin with edit access to something they don't own can invite a
-- person to it on the owner's behalf. The invitation is between the owner and
-- that person: the owner has to approve it, and the person has to accept a
-- collaboration with the owner (if they aren't collaborating already) before
-- the role is granted. proposer_id records who asked.
--
--   status: requested  waiting for the owner
--           approved   waiting for the invitee to accept
--           granted    the role has been given (a record from then on)
--           declined   the owner said no
--           cancelled  withdrawn, or the collaboration was declined or ended
--
-- The owner's email carries a link that approves or declines without signing
-- in; only the token's hash is kept, and it lapses after token_expires_at.
--
-- object_id has no foreign key (it may be any of five kinds); ownership is
-- checked again when the role is granted.
--
-- Apply after 074_document_page_count.sql:
--
--   psql case_manager -f db/migrations/075_admin_invitations.sql

BEGIN;

CREATE TABLE admin_invitations (
    id           BIGSERIAL PRIMARY KEY,
    owner_id     BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    invitee_id   BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    proposer_id  BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind         TEXT NOT NULL CHECK (kind IN ('cause', 'case', 'allegation', 'report', 'source')),
    object_id    TEXT NOT NULL,
    role         TEXT NOT NULL CHECK (role IN ('viewer', 'creator', 'editor')),
    status       TEXT NOT NULL DEFAULT 'requested'
                 CHECK (status IN ('requested', 'approved', 'granted', 'declined', 'cancelled')),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    decided_at   TIMESTAMPTZ,
    token_hash       TEXT NOT NULL UNIQUE,
    token_expires_at TIMESTAMPTZ NOT NULL,
    CHECK (owner_id <> invitee_id)
);
-- One open invitation per person per object.
CREATE UNIQUE INDEX admin_invitations_open_idx ON admin_invitations (invitee_id, kind, object_id)
    WHERE status IN ('requested', 'approved');
CREATE INDEX admin_invitations_owner_idx ON admin_invitations (owner_id);
CREATE INDEX admin_invitations_object_idx ON admin_invitations (kind, object_id);

COMMIT;
