-- When each user last made a signed-in request, for the admin page's Users
-- tab. Kept on the user's row, not on the session, so it survives signing out.
ALTER TABLE users ADD COLUMN last_active_at TIMESTAMPTZ;

-- Before this, the only trace of activity was signing in.
UPDATE users u SET last_active_at = (SELECT max(s.created_at) FROM user_sessions s WHERE s.user_id = u.id);
