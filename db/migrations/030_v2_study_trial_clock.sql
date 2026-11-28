-- Account for active trial time and durable quota waits across v2 activity resumes.
CREATE TABLE benchmark_study_trial_clock (
    trial_id uuid PRIMARY KEY REFERENCES benchmark_study_trials(trial_id) ON DELETE CASCADE,
    active_ms bigint NOT NULL DEFAULT 0 CHECK (active_ms BETWEEN 0 AND 5000),
    active_started_at timestamptz,
    quota_wait_ms bigint NOT NULL DEFAULT 0 CHECK (quota_wait_ms >= 0),
    resume_delay_ms bigint NOT NULL DEFAULT 0 CHECK (resume_delay_ms >= 0),
    wait_count integer NOT NULL DEFAULT 0 CHECK (wait_count >= 0),
    waiting_since timestamptz,
    not_before timestamptz,
    wait_reason text,
    stop_reason text,
    CHECK ((waiting_since IS NULL AND not_before IS NULL AND wait_reason IS NULL)
        OR (waiting_since IS NOT NULL AND not_before IS NOT NULL AND wait_reason IS NOT NULL))
);

CREATE TABLE benchmark_study_quota_waits (
    trial_id uuid NOT NULL REFERENCES benchmark_study_trial_clock(trial_id) ON DELETE CASCADE,
    wait_index integer NOT NULL CHECK (wait_index > 0),
    reason text NOT NULL,
    started_at timestamptz NOT NULL,
    eligible_at timestamptz NOT NULL,
    resumed_at timestamptz,
    quota_wait_ms bigint CHECK (quota_wait_ms >= 0),
    resume_delay_ms bigint CHECK (resume_delay_ms >= 0),
    PRIMARY KEY (trial_id, wait_index),
    CHECK ((resumed_at IS NULL AND quota_wait_ms IS NULL AND resume_delay_ms IS NULL)
        OR (resumed_at IS NOT NULL AND quota_wait_ms IS NOT NULL AND resume_delay_ms IS NOT NULL))
);
