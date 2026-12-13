-- Grants that were revoked before migration 0004 ran got a binding back from it: 0004 looked at
-- the newest grant event, not at what happened to that grant afterwards. A revoked grant leaves
-- no holder of its generation (a reopen, a rejected verdict or a failed evidence check clears it,
-- in every release), so such a binding is cleared, as the revocation itself did.
UPDATE tasks SET claimed_revision = NULL, claimed_sha256 = NULL
WHERE generation_holder IS NULL AND claimed_revision IS NOT NULL;

-- The sha256 of every applied migration file. Opening a board compares them with the bundled
-- files and refuses an edited migration (see SqliteRepository.migrate); migrations applied before
-- this one are recorded with the file they were checked against when it ran.
ALTER TABLE schema_migrations ADD COLUMN sha256 TEXT
    CHECK (sha256 IS NULL OR length(sha256) = 64);
