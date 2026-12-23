-- Tasks whose token or credit limit could not be checked, by week.
--
-- When an agent's possession ends and its task's spend stays unknown,
-- services/escalations writes `budget_unknown` on the task. It should fall
-- to nothing once the cost is measured (task a52e1fdf).
--
-- Read-only, over every workspace: run it as the owner role.
SELECT date_trunc('week', ts)::date AS week,
       count(DISTINCT entity_id) AS tasks_unknown
FROM activity_log
WHERE entity = 'task' AND action = 'budget_unknown'
GROUP BY 1
ORDER BY 1 DESC;
