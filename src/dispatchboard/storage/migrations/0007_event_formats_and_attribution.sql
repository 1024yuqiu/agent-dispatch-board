-- Per-format event boundaries and legacy completion attribution. Stored events are never
-- rewritten: the boundaries say how to read them.
--
-- Event ids follow commit order, so each historical event format is a prefix range of ids.
-- events_format2_through: everything written before the completion-record schema (the previous
-- single boundary that migrations 0004 and 0005 stored). events_format1_through: the part of that
-- range written by the first release. The first release never wrote acknowledgements,
-- revocations or verdicts, and its grants and reports name no revision, so the first event that
-- has any of these ends its range. Before that event only shapes that never changed can follow
-- (creations, notes, progress, renewals, releases, expiries), so the boundary is exact for every
-- event whose shape differs between the two formats.

INSERT OR REPLACE INTO board_meta (key, value)
SELECT 'events_format2_through',
       COALESCE((SELECT value FROM board_meta WHERE key = 'legacy_events_through'),
                CAST(COALESCE(MAX(id), 0) AS TEXT))
FROM events;

INSERT OR REPLACE INTO board_meta (key, value)
SELECT 'events_format1_through',
       CAST(COALESCE(
           (SELECT MIN(e.id) - 1 FROM events e
             WHERE e.id <= b.f2
               AND (e.type IN ('acknowledged', 'revoked', 'reviewed')
                    OR (e.type IN ('claimed', 'force_takeover')
                        AND json_extract(e.data, '$.revision') IS NOT NULL)
                    OR (e.type = 'status' AND json_extract(e.data, '$.cause') = 'report'
                        AND json_extract(e.data, '$.revision') IS NOT NULL))),
           b.f2) AS TEXT)
FROM (SELECT CAST(value AS INTEGER) AS f2 FROM board_meta
       WHERE key = 'events_format2_through') AS b;

DELETE FROM board_meta WHERE key = 'legacy_events_through';

-- A completion reported before the completion record existed cannot be attributed with
-- certainty: the second release let a finished task's brief change without a reopen, and the
-- first release's completions name no revision at all. Those completions are "legacy"; no
-- verdict on them counts as verified quality.
ALTER TABLE tasks ADD COLUMN completion_attribution TEXT
    CHECK (completion_attribution IS NULL OR completion_attribution IN ('recorded', 'legacy'));

UPDATE tasks
SET completion_attribution = CASE
        WHEN completion_event_id <= (SELECT CAST(value AS INTEGER) FROM board_meta
                                      WHERE key = 'events_format2_through')
        THEN 'legacy' ELSE 'recorded' END
WHERE completion_event_id IS NOT NULL;
