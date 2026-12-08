-- Initiatives, their status history and target-outcome pairs.

-- One row is one program at one company. Its current status comes from the events.
CREATE TABLE initiatives (
    id                bigserial PRIMARY KEY,
    ticker            text NOT NULL REFERENCES companies (ticker),
    name              text NOT NULL,
    description       text,
    business_function text,
    scope             text CHECK (scope IN ('ai_specific', 'ai_and_digital', 'broad_technology')),
    aliases           text[] NOT NULL DEFAULT '{}',
    merged_into_id    bigint REFERENCES initiatives (id),
    review_status     text NOT NULL DEFAULT 'proposed'
                      CHECK (review_status IN ('proposed', 'confirmed', 'rejected')),
    embedding         vector(768),     -- name and description, used to find link candidates
    run_id            bigint REFERENCES pipeline_runs (id),
    created_at        timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX initiatives_company ON initiatives (ticker);

ALTER TABLE disclosures
    ADD CONSTRAINT disclosures_initiative_fk
    FOREIGN KEY (initiative_id) REFERENCES initiatives (id);

-- One row is one step in a program's progress, always backed by a disclosure.
-- gone_quiet and insufficient_data aren't stored: they are worked out when read.
CREATE TABLE initiative_status_events (
    id             bigserial PRIMARY KEY,
    initiative_id  bigint NOT NULL REFERENCES initiatives (id) ON DELETE CASCADE,
    status         text NOT NULL CHECK (status IN
                   ('announced', 'pilot', 'rollout', 'scaled', 'outcome_reported', 'paused_or_ended')),
    fiscal_period  text NOT NULL,
    disclosure_id  bigint NOT NULL REFERENCES disclosures (id),
    run_id         bigint REFERENCES pipeline_runs (id),
    created_at     timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX status_events_initiative ON initiative_status_events (initiative_id, fiscal_period);

-- One row is one stated goal paired with what was reported later.
CREATE TABLE target_outcomes (
    id                    bigserial PRIMARY KEY,
    target_disclosure_id  bigint NOT NULL REFERENCES disclosures (id),
    outcome_disclosure_id bigint NOT NULL REFERENCES disclosures (id),
    confidence            real,
    review_status         text NOT NULL DEFAULT 'proposed'
                          CHECK (review_status IN ('proposed', 'confirmed', 'rejected')),
    run_id                bigint REFERENCES pipeline_runs (id),
    UNIQUE (target_disclosure_id, outcome_disclosure_id)
);
