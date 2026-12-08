-- Code rules for filing boilerplate, and reuse of decisions on text that repeats word for word.

-- The quote reduced to lower-case words, so the same sentence in two filings matches even when
-- punctuation, apostrophes or spacing differ.
ALTER TABLE disclosures
    ADD COLUMN quote_key text GENERATED ALWAYS AS
        (btrim(lower(regexp_replace(exact_quote, '\W+', ' ', 'g')))) STORED,
    -- Set when a code rule (not the LLM) marked the row as boilerplate, e.g. "section: Risk Factors".
    ADD COLUMN boilerplate_rule text,
    -- Set when the row's review or judge decision was copied from an identical quote.
    ADD COLUMN decision_copied_from bigint REFERENCES disclosures (id);

CREATE INDEX disclosures_quote_key ON disclosures (ticker, quote_key);
