-- Grants are bound to the brief revision they were issued for; tasks can carry an acceptance
-- requirement and a review verdict; idempotency keys for retried manager commands.

ALTER TABLE tasks ADD COLUMN claimed_revision INTEGER;
ALTER TABLE tasks ADD COLUMN claimed_sha256 TEXT
    CHECK (claimed_sha256 IS NULL OR length(claimed_sha256) = 64);
ALTER TABLE tasks ADD COLUMN acceptance TEXT;
ALTER TABLE tasks ADD COLUMN review_state TEXT
    CHECK (review_state IS NULL OR review_state IN ('accepted', 'rejected'));

-- Grants issued before this migration were bound to the revision current at that time; the
-- closest honest backfill is "the revision current now".
UPDATE tasks
SET claimed_revision = current_revision,
    claimed_sha256 = (SELECT sha256 FROM brief_revisions r
                      WHERE r.task_id = tasks.id AND r.revision = tasks.current_revision)
WHERE generation > 0;

-- The event type list is a CHECK constraint, so the table is rebuilt with the new types.
-- DROP TABLE does not fire the append-only triggers; the rows are copied unchanged.
CREATE TABLE events_v3 (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks (id) DEFERRABLE INITIALLY DEFERRED,
    ts      TEXT    NOT NULL,
    actor   TEXT    NOT NULL,
    type    TEXT    NOT NULL CHECK (type IN (
                'created', 'revised', 'claimed', 'renewed', 'progress', 'status', 'note',
                'artifact', 'released', 'lease_expired', 'claim_rejected', 'fence_rejected',
                'force_takeover', 'acknowledged', 'revoked', 'reviewed')),
    data    TEXT    NOT NULL DEFAULT '{}' CHECK (json_valid(data))
);

INSERT INTO events_v3 (id, task_id, ts, actor, type, data)
SELECT id, task_id, ts, actor, type, data FROM events ORDER BY id;

DROP TABLE events;

ALTER TABLE events_v3 RENAME TO events;

CREATE INDEX idx_events_task ON events (task_id, id);
CREATE INDEX idx_events_type ON events (type);

CREATE TRIGGER events_no_update
BEFORE UPDATE ON events
BEGIN
    SELECT RAISE(ABORT, 'the event log is append-only');
END;

CREATE TRIGGER events_no_delete
BEFORE DELETE ON events
BEGIN
    SELECT RAISE(ABORT, 'the event log is append-only');
END;

-- One row per (actor, key): the outcome of a create / force takeover, written in the same
-- transaction as the change itself, so a retried request can be answered without repeating it.
CREATE TABLE idempotency_keys (
    actor          TEXT    NOT NULL,
    key            TEXT    NOT NULL,
    operation      TEXT    NOT NULL,
    request_sha256 TEXT    NOT NULL CHECK (length(request_sha256) = 64),
    task_id        INTEGER NOT NULL REFERENCES tasks (id) DEFERRABLE INITIALLY DEFERRED,
    generation     INTEGER,
    created_at     TEXT    NOT NULL,
    PRIMARY KEY (actor, key)
);

CREATE TRIGGER idempotency_keys_no_update
BEFORE UPDATE ON idempotency_keys
BEGIN
    SELECT RAISE(ABORT, 'idempotency records are immutable');
END;

CREATE TRIGGER idempotency_keys_no_delete
BEFORE DELETE ON idempotency_keys
BEGIN
    SELECT RAISE(ABORT, 'idempotency records are immutable');
END;
