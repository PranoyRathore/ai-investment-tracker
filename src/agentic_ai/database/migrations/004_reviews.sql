-- One row is one human decision. The current decision is also saved on the reviewed row.

CREATE TABLE reviews (
    id           bigserial PRIMARY KEY,
    target_type  text NOT NULL CHECK (target_type IN
                 ('disclosure', 'initiative', 'link', 'criterion_score', 'time_measurement',
                  'target_outcome')),
    target_key   text NOT NULL,
    decision     text NOT NULL CHECK (decision IN
                 ('approved', 'edited', 'rejected', 'merged', 'unmerged')),
    before_json  jsonb,
    after_json   jsonb,
    note         text,
    created_at   timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX reviews_target ON reviews (target_type, target_key);
