CREATE TABLE ws_users (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    username varchar(48) COLLATE "C" NOT NULL UNIQUE CHECK (username ~ '^[a-z][a-z0-9_.-]{2,47}$'),
    password_hash text NOT NULL,
    role text NOT NULL CHECK (role IN ('viewer', 'operator', 'admin')),
    active boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE ws_sessions (
    token_hash bytea PRIMARY KEY CHECK (octet_length(token_hash) = 32),
    user_id bigint NOT NULL REFERENCES ws_users ON DELETE CASCADE,
    expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ws_sessions_user ON ws_sessions(user_id);
CREATE INDEX ws_sessions_expiry ON ws_sessions(expires_at);
CREATE TABLE ws_login_limits (
    bucket varchar(12) PRIMARY KEY,
    attempts integer NOT NULL,
    expires_at timestamptz NOT NULL
);
CREATE TABLE ws_audit (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at timestamptz NOT NULL DEFAULT now(),
    actor_id bigint REFERENCES ws_users,
    action varchar(48) NOT NULL,
    subject varchar(96)
);
CREATE INDEX ws_audit_recent ON ws_audit(at DESC);
