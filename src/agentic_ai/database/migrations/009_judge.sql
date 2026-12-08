-- The second check (LLM as a judge) on each disclosure. A disclosure the judge drops is hidden
-- from pages and KPIs until a reviewer approves it; one the judge keeps needs no review.

ALTER TABLE disclosures
    ADD COLUMN judge_verdict        text CHECK (judge_verdict IN ('keep', 'drop')),
    ADD COLUMN judge_problem        text,
    ADD COLUMN judge_reason         text,
    ADD COLUMN judge_confidence     real,
    ADD COLUMN judge_model          text,
    ADD COLUMN judge_prompt_version text;

CREATE OR REPLACE VIEW visible_disclosures AS
SELECT *
FROM disclosures
WHERE quote_verified
  AND review_status <> 'rejected'
  AND superseded_by_run_id IS NULL
  AND (judge_verdict IS DISTINCT FROM 'drop' OR review_status IN ('approved', 'edited'));
