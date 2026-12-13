-- The completion a done task rests on (the status event that reported it, and the brief
-- revision and digest it was reported against) and how its verdict was reached. Every review
-- names that completion; nothing can re-attach a verdict to a different one.

ALTER TABLE tasks ADD COLUMN completion_event_id INTEGER;
ALTER TABLE tasks ADD COLUMN completed_revision INTEGER;
ALTER TABLE tasks ADD COLUMN completed_sha256 TEXT
    CHECK (completed_sha256 IS NULL OR length(completed_sha256) = 64);
ALTER TABLE tasks ADD COLUMN review_method TEXT
    CHECK (review_method IS NULL OR review_method IN ('review', 'trusted_check', 'evidence_check'));

-- Backfill from the log: a finished task's completion is its newest status event into its
-- current (done or failed) status; the revision of a done is the one that event names or, for
-- first-schema events, the newest brief revision before it (event ids follow commit order); a
-- failure rests on the revision its grant was bound to.
UPDATE tasks
SET completion_event_id = (
    SELECT MAX(e.id) FROM events e
    WHERE e.task_id = tasks.id AND e.type = 'status'
      AND json_extract(e.data, '$.to') = tasks.status)
WHERE status IN ('done', 'failed');

UPDATE tasks
SET completed_revision = COALESCE(
    (SELECT json_extract(e.data, '$.revision') FROM events e WHERE e.id = tasks.completion_event_id),
    (SELECT MAX(json_extract(r.data, '$.revision')) FROM events r
      WHERE r.task_id = tasks.id AND r.type IN ('created', 'revised')
        AND r.id < tasks.completion_event_id))
WHERE completion_event_id IS NOT NULL AND status = 'done';

UPDATE tasks SET completed_revision = NULLIF(claimed_revision, 0)
WHERE completion_event_id IS NOT NULL AND status = 'failed';

UPDATE tasks
SET completed_sha256 = (SELECT b.sha256 FROM brief_revisions b
                        WHERE b.task_id = tasks.id AND b.revision = tasks.completed_revision)
WHERE completed_revision IS NOT NULL;

-- Verdicts of the second release: an automatic checker was an evidence check.
UPDATE tasks
SET review_method = (
    SELECT CASE WHEN json_extract(e.data, '$.checker') IS NOT NULL THEN 'evidence_check'
                ELSE 'review' END
    FROM events e WHERE e.task_id = tasks.id AND e.type = 'reviewed' ORDER BY e.id DESC LIMIT 1)
WHERE review_state IS NOT NULL;

UPDATE tasks SET acceptance = 'evidence:' || substr(acceptance, 9)
WHERE acceptance LIKE 'checker:%';

-- Events written so far follow the previous schema (reviews without a completion id).
INSERT OR REPLACE INTO board_meta (key, value)
SELECT 'legacy_events_through', CAST(COALESCE(MAX(id), 0) AS TEXT) FROM events;
