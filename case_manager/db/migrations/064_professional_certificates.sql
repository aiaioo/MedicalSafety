-- A user who says on the My account page that they are an advocate or a doctor uploads certificates showing it:
-- kept encrypted (encryptor.py), one row per uploaded file. Having a row for a profession is the statement itself,
-- so there is no separate flag. Nobody checks the certificates: the user affirms, on uploading, that they are what they say and that the
-- upload proves their right to practise as it.
CREATE TABLE user_certificates (
    id          BIGSERIAL   PRIMARY KEY,
    user_id     BIGINT      NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    profession  TEXT        NOT NULL CHECK (profession IN ('advocate', 'doctor')),
    certificate BYTEA       NOT NULL,  -- a re-encoded JPEG, or the PDF as uploaded
    pages       INTEGER     NOT NULL,  -- 1 for an image
    affirmed_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX user_certificates_user ON user_certificates (user_id, profession);
