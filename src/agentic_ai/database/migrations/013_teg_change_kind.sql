-- More judgments the LLM makes for every TEG measurement, so rules it might skip become fields
-- it has to fill:
--   what_changed: time, volume, productivity or outcome (only time counts)
--   achieved: a result already achieved, not a goal or forecast (only achieved counts)
-- and a published percentage range ("between 50% and 90%") is kept as low and high.

ALTER TABLE time_measurements
    ADD COLUMN what_changed text CHECK (what_changed IN ('time', 'volume', 'productivity', 'outcome')),
    ADD COLUMN achieved boolean,
    ADD COLUMN reduction_low numeric,
    ADD COLUMN reduction_high numeric;
