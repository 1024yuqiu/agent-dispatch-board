-- A manager acceptance of a task that requires a trusted check, without that check's result, is
-- its own verdict method ("manager_override", never verified). Evidence-presence observations are
-- stored apart from the verdict, so they no longer fill the review slot.

-- A column's CHECK cannot be altered in place: add the new column, copy, drop, rename.
ALTER TABLE tasks ADD COLUMN review_method_next TEXT
    CHECK (review_method_next IS NULL OR review_method_next IN
           ('review', 'trusted_check', 'evidence_check', 'manager_override'));

UPDATE tasks SET review_method_next = review_method;

ALTER TABLE tasks DROP COLUMN review_method;

ALTER TABLE tasks RENAME COLUMN review_method_next TO review_method;

ALTER TABLE tasks ADD COLUMN evidence_state TEXT
    CHECK (evidence_state IS NULL OR evidence_state IN ('accepted', 'rejected'));

-- Earlier evidence checks took the review slot: move their result to the observation.
UPDATE tasks
SET evidence_state = review_state, review_state = NULL, review_method = NULL
WHERE review_method = 'evidence_check';

-- Earlier releases called an acceptance without the required trusted check a plain review.
UPDATE tasks SET review_method = 'manager_override'
WHERE review_method = 'review' AND review_state = 'accepted' AND acceptance LIKE 'trusted:%';
