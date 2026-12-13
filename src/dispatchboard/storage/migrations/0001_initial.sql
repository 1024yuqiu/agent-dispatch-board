-- Initial schema: tasks, immutable brief revisions, append-only event log.

CREATE TABLE tasks (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    status            TEXT    NOT NULL
                      CHECK (status IN ('queued', 'running', 'blocked', 'done', 'failed')),
    priority          INTEGER NOT NULL DEFAULT 0,
    labels            TEXT    NOT NULL DEFAULT '[]' CHECK (json_valid(labels)),
    created_by        TEXT    NOT NULL,
    created_at        TEXT    NOT NULL,
    updated_at        TEXT    NOT NULL,
    current_revision  INTEGER NOT NULL CHECK (current_revision >= 1),
    generation        INTEGER NOT NULL DEFAULT 0 CHECK (generation >= 0),
    lease_owner       TEXT,
    lease_expires_at  TEXT,
    generation_holder TEXT,
    progress          INTEGER CHECK (progress IS NULL OR progress BETWEEN 0 AND 100),
    CHECK ((lease_owner IS NULL) = (lease_expires_at IS NULL)),
    -- Fail-closed creation: a task row cannot be committed unless the brief revision it points
    -- at exists. Deferred so the task and its first revision can be written in one transaction.
    FOREIGN KEY (id, current_revision)
        REFERENCES brief_revisions (task_id, revision) DEFERRABLE INITIALLY DEFERRED
);

CREATE INDEX idx_tasks_status ON tasks (status, priority DESC, id);
CREATE INDEX idx_tasks_lease ON tasks (lease_expires_at) WHERE lease_owner IS NOT NULL;

-- A fencing token never goes backwards.
CREATE TRIGGER tasks_generation_monotonic
BEFORE UPDATE OF generation ON tasks
WHEN NEW.generation < OLD.generation
BEGIN
    SELECT RAISE(ABORT, 'generation must never decrease');
END;

CREATE TABLE brief_revisions (
    task_id    INTEGER NOT NULL REFERENCES tasks (id) DEFERRABLE INITIALLY DEFERRED,
    revision   INTEGER NOT NULL CHECK (revision >= 1),
    title      TEXT    NOT NULL,
    body       TEXT    NOT NULL,
    sha256     TEXT    NOT NULL CHECK (length(sha256) = 64),
    created_by TEXT    NOT NULL,
    created_at TEXT    NOT NULL,
    PRIMARY KEY (task_id, revision)
);

CREATE TRIGGER brief_revisions_sequential
BEFORE INSERT ON brief_revisions
WHEN NEW.revision <> COALESCE(
    (SELECT MAX(revision) FROM brief_revisions WHERE task_id = NEW.task_id), 0) + 1
BEGIN
    SELECT RAISE(ABORT, 'brief revisions must be appended in order');
END;

CREATE TRIGGER brief_revisions_no_update
BEFORE UPDATE ON brief_revisions
BEGIN
    SELECT RAISE(ABORT, 'brief revisions are immutable');
END;

CREATE TRIGGER brief_revisions_no_delete
BEFORE DELETE ON brief_revisions
BEGIN
    SELECT RAISE(ABORT, 'brief revisions are immutable');
END;

CREATE TABLE events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks (id) DEFERRABLE INITIALLY DEFERRED,
    ts      TEXT    NOT NULL,
    actor   TEXT    NOT NULL,
    type    TEXT    NOT NULL CHECK (type IN (
                'created', 'revised', 'claimed', 'renewed', 'progress', 'status', 'note',
                'artifact', 'released', 'lease_expired', 'claim_rejected', 'fence_rejected',
                'force_takeover')),
    data    TEXT    NOT NULL DEFAULT '{}' CHECK (json_valid(data))
);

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

-- Tasks are never deleted either: their history must stay resolvable.
CREATE TRIGGER tasks_no_delete
BEFORE DELETE ON tasks
BEGIN
    SELECT RAISE(ABORT, 'tasks cannot be deleted');
END;
