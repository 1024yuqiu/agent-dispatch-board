-- Mark the file as a dispatch board database ("DSPB"), so the CLI can tell its own databases
-- from unrelated files before it ever migrates, resets or deletes anything.

PRAGMA application_id = 1146310722;

CREATE TABLE board_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

INSERT INTO board_meta (key, value) VALUES ('schema_owner', 'agent-dispatch-board');
