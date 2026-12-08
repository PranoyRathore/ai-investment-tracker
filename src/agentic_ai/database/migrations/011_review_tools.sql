-- Review tools: decisions that came from another decision (copies to identical quotes, the
-- disclosures of an initiative card, bulk actions) point to it, so one undo reverses them all.
ALTER TABLE reviews
    ADD COLUMN parent_review_id bigint REFERENCES reviews (id),
    ADD COLUMN undone_at        timestamptz;

CREATE INDEX reviews_parent ON reviews (parent_review_id);
CREATE INDEX reviews_recent ON reviews (id DESC) WHERE parent_review_id IS NULL;

-- Second check on criterion scores: a separate LLM call re-reads the evidence and agrees with
-- the score or suggests another. Scores it agrees with need no review.
ALTER TABLE criterion_scores
    ADD COLUMN check_verdict        text CHECK (check_verdict IN ('agree', 'disagree')),
    ADD COLUMN check_score          real CHECK (check_score IN (0, 0.5, 1)),
    ADD COLUMN check_reason         text,
    ADD COLUMN check_model          text,
    ADD COLUMN check_prompt_version text;
