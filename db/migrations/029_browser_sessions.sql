-- Browser credentials are opaque; only their digests are stored. Login
-- challenges are single-use and bound to the initiating browser cookie.
CREATE TABLE hosted_login_challenges (
 state_hash text PRIMARY KEY,
 browser_hash text NOT NULL,
 code_verifier text NOT NULL,
 nonce text NOT NULL,
 expires_at timestamptz NOT NULL
);
CREATE TABLE hosted_browser_sessions (
 session_hash text PRIMARY KEY,
 csrf_hash text NOT NULL,
 issuer text NOT NULL,
 subject text NOT NULL,
 expires_at timestamptz NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX hosted_login_challenges_expiry ON hosted_login_challenges(expires_at);
CREATE INDEX hosted_browser_sessions_expiry ON hosted_browser_sessions(expires_at);
REVOKE ALL ON hosted_login_challenges, hosted_browser_sessions FROM PUBLIC;
GRANT SELECT,INSERT,DELETE ON hosted_login_challenges, hosted_browser_sessions TO agentproof_runtime;
