-- Companies, documents and passages, with the keyword and filter indexes.
-- The HNSW index on passages.embedding is built in 002, once vectors exist.

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE companies (
    ticker  text PRIMARY KEY,
    cik     integer,
    name    text NOT NULL
);

-- One row is one file. An 8-K with two exhibits is three rows that share an accession.
CREATE TABLE documents (
    id                bigserial PRIMARY KEY,
    ticker            text REFERENCES companies (ticker),
    doc_type          text,
    accession         text,
    fiscal_period     text,
    published_on      date,
    source            text NOT NULL,
    source_url        text,
    raw_path          text,          -- path under data/raw/, empty only for not_available
    file_name         text,
    content_hash      text,
    is_current        boolean NOT NULL DEFAULT true,
    status            text NOT NULL DEFAULT 'pending'
                      CHECK (status IN ('pending', 'chunked', 'ready', 'failed',
                                        'needs_attention', 'not_available')),
    attempts          integer NOT NULL DEFAULT 0,
    last_error        text,
    next_retry_at     timestamptz,
    passage_count     integer NOT NULL DEFAULT 0,
    embedded_count    integer NOT NULL DEFAULT 0,
    segmenter_version text,
    embedding_model   text,
    first_seen_at     timestamptz NOT NULL DEFAULT now(),
    updated_at        timestamptz NOT NULL DEFAULT now(),
    CHECK (ticker IS NOT NULL OR status = 'needs_attention')
);

CREATE UNIQUE INDEX documents_file_version ON documents (raw_path, content_hash)
    WHERE raw_path IS NOT NULL;
CREATE UNIQUE INDEX documents_not_available ON documents (ticker, doc_type, fiscal_period)
    WHERE status = 'not_available';
CREATE INDEX documents_company_period ON documents (ticker, fiscal_period);
CREATE INDEX documents_status ON documents (status);
CREATE INDEX documents_accession ON documents (accession);

-- One row is one chunk of text, about a paragraph.
CREATE TABLE passages (
    id            text PRIMARY KEY,   -- hash of document fingerprint, position and text
    document_id   bigint NOT NULL REFERENCES documents (id) ON DELETE RESTRICT,
    ticker        text NOT NULL,
    doc_type      text,
    fiscal_period text,
    published_on  date,
    section       text,
    speaker       text,
    speaker_role  text,
    call_part     text,
    page          integer,
    position      integer NOT NULL,
    char_start    integer,
    char_end      integer,
    is_table      boolean NOT NULL DEFAULT false,   -- table rows are kept out of embeddings
    text          text NOT NULL,
    text_hash     text NOT NULL,
    tsv           tsvector GENERATED ALWAYS AS (to_tsvector('english', text)) STORED,
    embedding     vector(768)
);

CREATE INDEX passages_tsv ON passages USING gin (tsv);
CREATE INDEX passages_company_period ON passages (ticker, fiscal_period);
CREATE INDEX passages_document ON passages (document_id, position);
CREATE INDEX passages_text_hash ON passages (text_hash);
