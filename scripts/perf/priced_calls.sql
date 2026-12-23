-- Weekly share of model calls whose provider cost is known.
--
-- A call without a price is in the total and not in the share, which is the
-- point: it is the figure that falls when a model is used before its price is
-- added to services/provider_prices. Token kinds are recorded only for model
-- calls, and only since migration 0128, so older rows are not counted.
--
-- Read-only, over every workspace: run it as the owner role.
SELECT date_trunc('week', created_at)::date AS week,
       count(*) AS calls,
       count(provider_cost) AS with_cost,
       round(count(provider_cost)::numeric / count(*), 4) AS share
FROM usage_record
WHERE cache_read_tokens IS NOT NULL
  AND basis <> 'local'  -- no provider, so no cost to know
GROUP BY 1
ORDER BY 1 DESC
