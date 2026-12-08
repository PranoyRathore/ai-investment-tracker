-- Published times can be bounds ("over 8 hours", "under 30 seconds"). Keep them as published,
-- so a TEG built from a bound stays a bound (">99%") rather than looking exact.

ALTER TABLE time_measurements
    ADD COLUMN before_bound text CHECK (before_bound IN ('exact', 'more_than', 'less_than', 'about')),
    ADD COLUMN after_bound  text CHECK (after_bound IN ('exact', 'more_than', 'less_than', 'about'));
