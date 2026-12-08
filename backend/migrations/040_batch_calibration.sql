-- 040: 两台采集机 × 三百张复拍读数对 4955 张原型的规模校勘
-- 设计原则：批次与条目自然键幂等；对照/判定只产生一次；分不清的进待核队列，不得签单。

CREATE TABLE capture_devices (
    machine_id text PRIMARY KEY CHECK (machine_id ~ '^[A-Z0-9-]{3,35}$'),
    display_name text NOT NULL,
    machine_role text NOT NULL CHECK (machine_role IN ('reference', 'field')),
    calibration jsonb NOT NULL DEFAULT '{}'::jsonb,
    calibrated_at timestamptz,
    calibrated_by text REFERENCES users(username),
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE calibration_samples (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_ref text NOT NULL UNIQUE,
    machine_id text NOT NULL REFERENCES capture_devices(machine_id),
    sample_key text NOT NULL CHECK (sample_key ~ '^[A-Z0-9-]{3,35}$'),
    sample_kind text NOT NULL CHECK (sample_kind IN ('known_old', 'known_new', 'paint_chip')),
    pair_key text,
    known_code text REFERENCES disc_accessions(code),
    label_hex text NOT NULL CHECK (label_hex ~ '^[0-9a-f]{16}$'),
    radii jsonb NOT NULL CHECK (jsonb_array_length(radii) = 6),
    reference_hex text CHECK (reference_hex IS NULL OR reference_hex ~ '^[0-9a-f]{16}$'),
    reference_radii jsonb CHECK (reference_radii IS NULL OR jsonb_array_length(reference_radii) = 6),
    note text,
    received_by text NOT NULL REFERENCES users(username),
    received_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (machine_id, sample_key)
);

CREATE TABLE ingest_batches (
    batch_key text PRIMARY KEY CHECK (batch_key ~ '^[A-Z0-9-]{3,40}$'),
    title text NOT NULL CHECK (char_length(title) BETWEEN 3 AND 120),
    machine_id text NOT NULL REFERENCES capture_devices(machine_id),
    entry_point text NOT NULL DEFAULT 'label_intake'
        CHECK (entry_point IN ('label_intake', 'read_only_receipt', 'mixed')),
    status text NOT NULL DEFAULT 'open'
        CHECK (status IN ('open', 'receiving', 'complete', 'interrupted', 'closed')),
    expected_items integer NOT NULL DEFAULT 0 CHECK (expected_items >= 0),
    received_items integer NOT NULL DEFAULT 0 CHECK (received_items >= 0),
    matched_items integer NOT NULL DEFAULT 0 CHECK (matched_items >= 0),
    review_items integer NOT NULL DEFAULT 0 CHECK (review_items >= 0),
    unmatched_items integer NOT NULL DEFAULT 0 CHECK (unmatched_items >= 0),
    idempotency_key text UNIQUE,
    created_by text NOT NULL REFERENCES users(username),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz
);

CREATE TABLE batch_observations (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    observation_code text NOT NULL UNIQUE CHECK (observation_code ~ '^[A-Z0-9-]{3,40}$'),
    batch_key text NOT NULL REFERENCES ingest_batches(batch_key),
    item_key text NOT NULL CHECK (item_key ~ '^[A-Z0-9-]{3,40}$'),
    machine_id text NOT NULL REFERENCES capture_devices(machine_id),
    physical_key text NOT NULL CHECK (physical_key ~ '^[A-Z0-9-]{3,40}$'),
    label_hex text NOT NULL CHECK (label_hex ~ '^[0-9a-f]{16}$'),
    radii jsonb NOT NULL CHECK (jsonb_array_length(radii) = 6),
    optical_ref text NOT NULL UNIQUE,
    damage_flag boolean NOT NULL DEFAULT false,
    content_sha text CHECK (content_sha IS NULL OR content_sha ~ '^[0-9a-f]{64}$'),
    payload jsonb NOT NULL DEFAULT '{}'::jsonb,
    compare_state text NOT NULL DEFAULT 'pending' CHECK (compare_state IN ('pending', 'done')),
    created_by text NOT NULL REFERENCES users(username),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (batch_key, item_key)
);
CREATE INDEX idx_batch_obs_batch ON batch_observations(batch_key, id);
CREATE INDEX idx_batch_obs_physical ON batch_observations(physical_key);
CREATE INDEX idx_batch_obs_machine ON batch_observations(machine_id);
CREATE INDEX idx_batch_obs_state ON batch_observations(compare_state);

-- 每条读数至多一条对照判定；重试只取回这一行，绝不新增。
CREATE TABLE observation_matches (
    observation_code text PRIMARY KEY REFERENCES batch_observations(observation_code),
    engine_version text NOT NULL,
    calibration_digest text NOT NULL CHECK (length(calibration_digest) = 64),
    calibrated_hex text NOT NULL CHECK (calibrated_hex ~ '^[0-9a-f]{16}$'),
    calibrated_radii jsonb NOT NULL CHECK (jsonb_array_length(calibrated_radii) = 6),
    best_code text REFERENCES disc_accessions(code),
    best_orientation text CHECK (best_orientation IN ('face', 'mirrored')),
    best_distance real NOT NULL CHECK (best_distance >= 0),
    margin real NOT NULL,
    cross_code_gap real,
    verdict text NOT NULL CHECK (verdict IN ('matched', 'review', 'unmatched')),
    reason_codes jsonb NOT NULL DEFAULT '[]'::jsonb,
    candidates jsonb NOT NULL,
    computed_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX idx_match_verdict ON observation_matches(verdict);
CREATE INDEX idx_match_best_code ON observation_matches(best_code);

-- 待核队列：反印/同色近邻分不清、跨台冲突、超阈值或严重掉漆，一律先入队。
CREATE TABLE review_queue (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    observation_code text NOT NULL UNIQUE REFERENCES batch_observations(observation_code),
    batch_key text NOT NULL REFERENCES ingest_batches(batch_key),
    machine_id text NOT NULL,
    physical_key text NOT NULL,
    reason_codes jsonb NOT NULL,
    proposed_code text REFERENCES disc_accessions(code),
    proposed_orientation text,
    best_distance real,
    margin real,
    status text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'confirmed', 'rejected')),
    resolution_code text REFERENCES disc_accessions(code),
    resolution_note text,
    resolved_by text REFERENCES users(username),
    resolved_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX idx_review_status ON review_queue(status, id);
CREATE INDEX idx_review_physical ON review_queue(physical_key);
CREATE INDEX idx_review_batch ON review_queue(batch_key);

-- 同一实物盘跨台认回的馆藏号共识。
CREATE TABLE physical_identity (
    physical_key text PRIMARY KEY CHECK (physical_key ~ '^[A-Z0-9-]{3,40}$'),
    canonical_code text REFERENCES disc_accessions(code),
    consensus text NOT NULL CHECK (consensus IN ('agreed', 'conflict', 'pending', 'unresolved')),
    readings jsonb NOT NULL DEFAULT '{}'::jsonb,
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX idx_identity_code ON physical_identity(canonical_code);
CREATE INDEX idx_identity_consensus ON physical_identity(consensus);
