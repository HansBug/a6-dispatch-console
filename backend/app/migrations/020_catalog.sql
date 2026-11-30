CREATE TABLE ws_catalog (
    singleton boolean PRIMARY KEY CHECK (singleton),
    revision bigint NOT NULL CHECK (revision >= 1),
    color_revision bigint NOT NULL CHECK (color_revision >= 1)
);
INSERT INTO ws_catalog VALUES (true, 1, 1);

CREATE TABLE ws_vendors (
    key text PRIMARY KEY,
    label text NOT NULL,
    color text NOT NULL CHECK (color ~ '^#[0-9a-f]{6}$')
);
INSERT INTO ws_vendors VALUES
    ('openai','OpenAI','#137a69'), ('anthropic','Anthropic','#ab5f32'), ('other','其他','#6b7280');

-- The primary native identity is registered once per installation.
CREATE TABLE ws_native_binding (
    singleton boolean PRIMARY KEY CHECK (singleton),
    model text COLLATE "C" NOT NULL,
    protocol text NOT NULL CHECK (protocol='responses'),
    vendor text NOT NULL REFERENCES ws_vendors,
    group_id bigint NOT NULL CHECK (group_id > 0),
    channel_id bigint NOT NULL CHECK (channel_id > 0),
    UNIQUE (model,protocol,vendor,group_id,channel_id)
);

CREATE TABLE ws_models (
    model text COLLATE "C" PRIMARY KEY CHECK (model ~ '^[a-z0-9][a-z0-9._-]{0,78}$'),
    display_name text NOT NULL CHECK (length(display_name) BETWEEN 1 AND 100),
    protocol text NOT NULL CHECK (protocol IN ('responses','messages','chat')),
    mode text NOT NULL CHECK (mode IN ('active','watch_only')),
    enabled boolean NOT NULL DEFAULT true,
    vendor text NOT NULL REFERENCES ws_vendors,
    aliases text[] NOT NULL DEFAULT '{}' CHECK (cardinality(aliases) <= 10),
    interval_seconds integer NOT NULL DEFAULT 300 CHECK (interval_seconds BETWEEN 30 AND 86400),
    ttl_seconds integer NOT NULL DEFAULT 900 CHECK (ttl_seconds BETWEEN interval_seconds AND 259200),
    official_url text,
    group_id bigint,
    channel_id bigint,
    verification jsonb,
    revision bigint NOT NULL CHECK (revision >= 1),
    archived_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK ((mode='watch_only' AND group_id IS NULL AND channel_id IS NULL)
        OR (mode='active' AND group_id IS NOT NULL AND channel_id IS NOT NULL
            AND enabled AND archived_at IS NULL)),
    FOREIGN KEY (model,protocol,vendor,group_id,channel_id)
        REFERENCES ws_native_binding(model,protocol,vendor,group_id,channel_id),
    CHECK (archived_at IS NULL OR NOT enabled)
);
-- Canonical names remain reserved even when archived. Live aliases share this namespace.
CREATE TABLE ws_model_names (
    name text COLLATE "C" PRIMARY KEY,
    model text NOT NULL REFERENCES ws_models
);
CREATE TABLE ws_model_history (
    revision bigint NOT NULL,
    model text NOT NULL REFERENCES ws_models,
    changed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    snapshot jsonb NOT NULL,
    PRIMARY KEY(revision, model)
);

CREATE TABLE ws_color_sources (
    model text PRIMARY KEY REFERENCES ws_models,
    source text NOT NULL CHECK (source IN ('native','market')),
    observed_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL CHECK (expires_at >= observed_at),
    as_of timestamptz NOT NULL,
    supplier_ids bigint[] NOT NULL CHECK (cardinality(supplier_ids) <= 128)
);
CREATE TABLE ws_merchant_colors (
    supplier_id bigint PRIMARY KEY CHECK (supplier_id > 0),
    color text NOT NULL CHECK (color ~ '^#[0-9a-f]{6}$'),
    selected boolean NOT NULL DEFAULT false,
    CONSTRAINT ws_merchant_color_unique UNIQUE(color) DEFERRABLE INITIALLY DEFERRED
);
