-- Processing runs, API usage counts and the HNSW index for semantic search.

CREATE TABLE pipeline_runs (
    id             bigserial PRIMARY KEY,
    stage          text NOT NULL,
    model          text,
    prompt_version text,
    tickers        text[],
    started_at     timestamptz NOT NULL DEFAULT now(),
    finished_at    timestamptz,
    input_tokens   bigint NOT NULL DEFAULT 0,
    output_tokens  bigint NOT NULL DEFAULT 0,
    llm_calls      integer NOT NULL DEFAULT 0,
    cached_calls   integer NOT NULL DEFAULT 0,
    status         text NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'done', 'failed')),
    error          text
);

-- Daily counts of embedding and LLM requests, so the worker can stay under the quota.
-- Google's daily quota resets at midnight Pacific time, so `day` is a Pacific date.
CREATE TABLE api_usage (
    day    date NOT NULL,
    kind   text NOT NULL,
    count  integer NOT NULL DEFAULT 0,
    PRIMARY KEY (day, kind)
);

CREATE INDEX passages_embedding_hnsw ON passages USING hnsw (embedding vector_cosine_ops);
