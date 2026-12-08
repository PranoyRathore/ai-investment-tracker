-- KPI evidence (criterion scores, time measurements), financial facts and KPI results.
-- KPI definitions live only in configs/kpis/*.yaml.

-- One row is one number from SEC's structured financial data. Restatements are new rows.
CREATE TABLE financial_facts (
    id            bigserial PRIMARY KEY,
    ticker        text NOT NULL REFERENCES companies (ticker),
    taxonomy      text NOT NULL,
    tag           text NOT NULL,
    unit          text NOT NULL,
    value         double precision NOT NULL,
    period_start  date,
    period_end    date NOT NULL,
    fiscal_year   integer,
    fiscal_part   text,
    form          text,
    accession     text,
    filed_on      date
);

CREATE INDEX financial_facts_lookup ON financial_facts (ticker, tag, fiscal_year);

-- One row is one LLM judgment of one rubric criterion for one company and period.
CREATE TABLE criterion_scores (
    id                   bigserial PRIMARY KEY,
    kpi_id               text NOT NULL,
    ticker               text NOT NULL REFERENCES companies (ticker),
    fiscal_period        text NOT NULL,
    dimension            text NOT NULL,
    criterion            text NOT NULL,
    score                real NOT NULL CHECK (score IN (0, 0.5, 1)),
    rationale            text,
    no_evidence          boolean NOT NULL DEFAULT false,
    evidence_verified    boolean NOT NULL DEFAULT false,  -- every quote passed the check
    reviewed_score       real CHECK (reviewed_score IN (0, 0.5, 1)),
    review_status        text NOT NULL DEFAULT 'unreviewed'
                         CHECK (review_status IN ('unreviewed', 'approved', 'edited', 'rejected')),
    model                text,
    prompt_version       text,
    cache_key            text,   -- the saved LLM answer this score came from
    run_id               bigint REFERENCES pipeline_runs (id),
    superseded_by_run_id bigint REFERENCES pipeline_runs (id),
    created_at           timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX criterion_scores_lookup ON criterion_scores (kpi_id, ticker, fiscal_period);

-- One row is one quote supporting a criterion score.
CREATE TABLE criterion_evidence (
    id                 bigserial PRIMARY KEY,
    criterion_score_id bigint NOT NULL REFERENCES criterion_scores (id) ON DELETE CASCADE,
    passage_id         text NOT NULL REFERENCES passages (id) ON DELETE RESTRICT,
    document_id        bigint NOT NULL REFERENCES documents (id),
    exact_quote        text NOT NULL,
    quote_verified     boolean NOT NULL DEFAULT false
);

CREATE INDEX criterion_evidence_score ON criterion_evidence (criterion_score_id);

-- One row is one published time measurement for one AI workflow.
CREATE TABLE time_measurements (
    id                   bigserial PRIMARY KEY,
    kpi_id               text NOT NULL,
    ticker               text NOT NULL REFERENCES companies (ticker),
    document_id          bigint NOT NULL REFERENCES documents (id),
    passage_id           text NOT NULL REFERENCES passages (id) ON DELETE RESTRICT,
    fiscal_period        text,
    published_on         date,
    workflow             text NOT NULL,
    before_value         double precision,
    before_low           double precision,
    before_high          double precision,
    before_unit          text,
    after_value          double precision,
    after_low            double precision,
    after_high           double precision,
    after_unit           text,
    reduction_value      double precision,
    reduction_bound      text CHECK (reduction_bound IN ('exact', 'more_than', 'about', 'up_to')),
    time_type            text CHECK (time_type IN ('T', 'C', 'W', 'S')),
    exact_quote          text NOT NULL,
    quote_verified       boolean NOT NULL DEFAULT false,
    numbers_verified     boolean NOT NULL DEFAULT false,
    review_status        text NOT NULL DEFAULT 'unreviewed'
                         CHECK (review_status IN ('unreviewed', 'approved', 'edited', 'rejected')),
    model                text,
    prompt_version       text,
    cache_key            text,
    run_id               bigint REFERENCES pipeline_runs (id),
    superseded_by_run_id bigint REFERENCES pipeline_runs (id),
    created_at           timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX time_measurements_company ON time_measurements (kpi_id, ticker);

-- One row is one KPI result: a value, or the reason there isn't one.
-- TEG has one row per company and workflow; the Base Score one per company and year.
CREATE TABLE kpi_values (
    id             bigserial PRIMARY KEY,
    kpi_id         text NOT NULL,
    ticker         text NOT NULL REFERENCES companies (ticker),
    fiscal_period  text NOT NULL DEFAULT '',
    workflow       text NOT NULL DEFAULT '',
    status         text NOT NULL CHECK (status IN ('computed', 'not_computable')),
    value          double precision,
    value_low      double precision,
    value_high     double precision,
    bound          text,
    unit           text,
    label          text,             -- e.g. TEG-C
    evidence_grade text,
    evidence_tier  text,
    reason         text,
    details        jsonb NOT NULL DEFAULT '{}',
    run_id         bigint REFERENCES pipeline_runs (id),
    computed_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (kpi_id, ticker, fiscal_period, workflow)
);

-- One row is one input used for a KPI result, pointing to exactly one source.
CREATE TABLE kpi_value_inputs (
    id                  bigserial PRIMARY KEY,
    kpi_value_id        bigint NOT NULL REFERENCES kpi_values (id) ON DELETE CASCADE,
    input_name          text NOT NULL,
    input_value         double precision,
    disclosure_id       bigint REFERENCES disclosures (id),
    financial_fact_id   bigint REFERENCES financial_facts (id),
    criterion_score_id  bigint REFERENCES criterion_scores (id),
    time_measurement_id bigint REFERENCES time_measurements (id),
    CHECK (num_nonnulls(disclosure_id, financial_fact_id, criterion_score_id,
                        time_measurement_id) = 1)
);

CREATE INDEX kpi_value_inputs_value ON kpi_value_inputs (kpi_value_id);
