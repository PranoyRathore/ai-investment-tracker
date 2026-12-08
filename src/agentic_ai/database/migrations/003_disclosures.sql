-- Disclosures, saved LLM answers and the view that pages read.

-- One row is one saved LLM answer for one input, so identical text isn't sent twice.
CREATE TABLE extraction_results (
    cache_key      text PRIMARY KEY,   -- hash of stage, input text, model and prompt version
    stage          text NOT NULL,
    text_hash      text NOT NULL,
    model          text NOT NULL,
    prompt_version text NOT NULL,
    output_json    jsonb NOT NULL,
    input_tokens   integer NOT NULL DEFAULT 0,
    output_tokens  integer NOT NULL DEFAULT 0,
    run_id         bigint REFERENCES pipeline_runs (id),
    created_at     timestamptz NOT NULL DEFAULT now()
);

-- One row records that a stage finished for a document under one version of its settings
-- (model, prompt version, search terms). A rerun with the same settings skips the document.
CREATE TABLE stage_progress (
    document_id  bigint NOT NULL REFERENCES documents (id),
    stage        text NOT NULL,
    version_key  text NOT NULL,
    run_id       bigint REFERENCES pipeline_runs (id),
    finished_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (document_id, stage)
);

-- One row is one statement a company made in a document.
CREATE TABLE disclosures (
    id                         bigserial PRIMARY KEY,
    document_id                bigint NOT NULL REFERENCES documents (id),
    passage_id                 text NOT NULL REFERENCES passages (id) ON DELETE RESTRICT,
    passage_text_hash          text NOT NULL,
    run_id                     bigint REFERENCES pipeline_runs (id),
    ticker                     text NOT NULL REFERENCES companies (ticker),
    fiscal_period              text,
    published_on               date,
    exact_quote                text NOT NULL,
    speaker_role               text,
    disclosure_type            text NOT NULL CHECK (disclosure_type IN
                               ('investment', 'deployment', 'outcome', 'target', 'strategy',
                                'risk_boilerplate')),
    summary                    text,
    initiative_name            text,
    initiative_stage           text CHECK (initiative_stage IN
                               ('announced', 'pilot', 'rollout', 'scaled', 'outcome_reported',
                                'paused_or_ended')),
    initiative_id              bigint,     -- foreign key added in 005
    link_confidence            real,
    link_status                text CHECK (link_status IN ('proposed', 'confirmed', 'rejected')),
    business_function          text,
    amount_value               double precision,
    amount_unit                text,
    amount_text                text,
    period_covered             text,
    scope                      text CHECK (scope IN ('ai_specific', 'ai_and_digital', 'broad_technology')),
    metric_name                text,
    metric_value               double precision,
    metric_unit                text,
    direction                  text CHECK (direction IN ('increase', 'decrease', 'flat')),
    is_forward_looking         boolean NOT NULL DEFAULT false,
    confidence                 real,
    quote_verified             boolean NOT NULL DEFAULT false,
    review_status              text NOT NULL DEFAULT 'unreviewed'
                               CHECK (review_status IN ('unreviewed', 'approved', 'edited', 'rejected')),
    duplicate_of_disclosure_id bigint REFERENCES disclosures (id),
    superseded_by_run_id       bigint REFERENCES pipeline_runs (id),
    model                      text,
    prompt_version             text,
    created_at                 timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX disclosures_company_period ON disclosures (ticker, fiscal_period);
CREATE INDEX disclosures_document ON disclosures (document_id);
CREATE INDEX disclosures_passage ON disclosures (passage_id);
CREATE INDEX disclosures_initiative ON disclosures (initiative_id);

-- Pages read this view: it hides failed quotes, rejected rows and rows replaced by a newer run.
CREATE VIEW visible_disclosures AS
SELECT *
FROM disclosures
WHERE quote_verified
  AND review_status <> 'rejected'
  AND superseded_by_run_id IS NULL;
