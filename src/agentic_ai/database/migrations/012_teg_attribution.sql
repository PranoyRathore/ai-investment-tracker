-- TEG counts only time savings caused by the company's own AI or digital investment. The LLM
-- judges this for every measurement and quotes the words that make the link, so passages the
-- search brings in for other reasons are assessed rather than assumed.
--   attribution: ai, digital or not_stated (the text doesn't tie the saving to technology)
--   attribution_evidence: the words naming the credited technology, copied from the text
--   attribution_verified: code found those words in the text the LLM read
--   own_process: the company's own operations, not customers using a product it sells
--   reduction_kind: whether the published percentage is less time or a speed-up ("40% faster")

ALTER TABLE time_measurements
    ADD COLUMN attribution text CHECK (attribution IN ('ai', 'digital', 'not_stated')),
    ADD COLUMN attribution_evidence text,
    ADD COLUMN attribution_verified boolean,
    ADD COLUMN own_process boolean,
    ADD COLUMN reduction_kind text CHECK (reduction_kind IN ('less_time', 'faster'));
