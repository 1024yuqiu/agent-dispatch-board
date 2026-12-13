-- Reconstruct the brief revision of every grant from the immutable event order.
--
-- Events are numbered under the write lock, in commit order, and a brief revision is always
-- appended in the same transaction as its created/revised event. So the revision a grant was
-- issued for is certain: the revision named by its claim/takeover event, or (for grants from the
-- first schema, whose events do not name one) the newest created/revised event before it; a
-- later acknowledgement moves it forward. Where the newest grant event is missing or does not
-- match the task's generation the binding is not certain: it becomes 0, which no brief revision
-- has, so the holder must acknowledge the current revision before it may complete the task.
-- Stored events are never rewritten.

CREATE TEMP TABLE legacy_grants AS
SELECT t.id AS task_id,
       t.generation AS generation,
       (SELECT MAX(e.id) FROM events e
         WHERE e.task_id = t.id AND e.type IN ('claimed', 'force_takeover')) AS grant_id,
       0 AS revision
FROM tasks t
WHERE t.generation > 0;

UPDATE legacy_grants
SET revision = COALESCE((
    SELECT COALESCE(
        (SELECT json_extract(a.data, '$.revision') FROM events a
          WHERE a.task_id = g.task_id AND a.type = 'acknowledged' AND a.id > g.id
          ORDER BY a.id DESC LIMIT 1),
        json_extract(g.data, '$.revision'),
        (SELECT MAX(json_extract(r.data, '$.revision')) FROM events r
          WHERE r.task_id = g.task_id AND r.type IN ('created', 'revised') AND r.id < g.id))
    FROM events g
    WHERE g.id = legacy_grants.grant_id
      AND json_extract(g.data, '$.generation') = legacy_grants.generation), 0);

UPDATE legacy_grants
SET revision = 0
WHERE revision <> 0
  AND NOT EXISTS (SELECT 1 FROM brief_revisions b
                  WHERE b.task_id = legacy_grants.task_id AND b.revision = legacy_grants.revision);

UPDATE tasks
SET claimed_revision = (SELECT l.revision FROM legacy_grants l WHERE l.task_id = tasks.id),
    claimed_sha256 = (SELECT b.sha256 FROM legacy_grants l
                      JOIN brief_revisions b ON b.task_id = l.task_id AND b.revision = l.revision
                      WHERE l.task_id = tasks.id)
WHERE id IN (SELECT task_id FROM legacy_grants);

DROP TABLE legacy_grants;

-- Events up to this id were written before the current event schema (claims without a
-- revision, acknowledgements that keep the generation, ...). The replay checker reads them
-- with the legacy rules; it never needs them rewritten.
INSERT OR REPLACE INTO board_meta (key, value)
SELECT 'legacy_events_through', CAST(COALESCE(MAX(id), 0) AS TEXT) FROM events;
