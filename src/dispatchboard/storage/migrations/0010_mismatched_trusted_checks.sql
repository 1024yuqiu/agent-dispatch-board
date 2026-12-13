-- The third release accepted a trusted check under any name, even when the task required another
-- one. Such an acceptance never had the required check's result: like the acceptances without a
-- check that migration 0008 relabels, it is a manager override, never verified. The verdict event
-- of the current completion names the check that was presented.
UPDATE tasks SET review_method = 'manager_override'
WHERE review_method = 'trusted_check' AND review_state = 'accepted'
  AND acceptance LIKE 'trusted:%'
  AND COALESCE((SELECT json_extract(e.data, '$.check.name') FROM events e
                 WHERE e.task_id = tasks.id AND e.type = 'reviewed'
                   AND json_extract(e.data, '$.method') = 'trusted_check'
                   AND json_extract(e.data, '$.completion_event_id') = tasks.completion_event_id
                 ORDER BY e.id DESC LIMIT 1), '') <> substr(acceptance, 9);
