-- An idempotent request is answered with its original outcome, not with today's task: store
-- that outcome (every field of the task right after the change) with the key. Records from the
-- previous schema have none; a replay of those can only report the current task.

ALTER TABLE idempotency_keys ADD COLUMN outcome TEXT
    CHECK (outcome IS NULL OR json_valid(outcome));
