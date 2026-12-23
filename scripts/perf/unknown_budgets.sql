-- Tasks whose token or credit limit could not be checked, by week.
--
-- An agent that ends a possession without declaring its cost leaves the
-- task's spend unknown, and services/escalations writes `budget_unknown` in
-- the task's history. `limited` is how many tasks have such a limit today, to
-- read the weekly figure against. It should fall once the cost is measured
-- (task a52e1fdf).
--
-- Read-only, over every workspace: run it as the owner role.
SELECT date_trunc('week', ts)::date AS week,
       count(DISTINCT entity_id) AS tasks_unknown,
       (SELECT count(*) FROM tasks
         WHERE budget_tokens IS NOT NULL OR budget_credits IS NOT NULL) AS limited
FROM activity_log
WHERE entity = 'task' AND action = 'budget_unknown'
GROUP BY 1
ORDER BY 1 DESC;
