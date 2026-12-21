\timing off
SET hnsw.iterative_scan = strict_order;
\echo === A current: OR + correlated EXISTS
EXPLAIN (ANALYZE, COSTS OFF, SUMMARY ON)
SELECT b.id FROM memory_blobs b
WHERE b.org_id = :'org' AND (b.project_id = :'p' OR (b.project_id IS NULL AND EXISTS (
  SELECT 1 FROM memory_blob_tags t WHERE t.blob_id = b.id AND t.tag_id = :'p')))
  AND b.fts @@ plainto_tsquery('simple', 'w17 w42')
ORDER BY ts_rank(b.fts, plainto_tsquery('simple', 'w17 w42')) DESC, b.id LIMIT 50;
\echo === B: OR + uncorrelated IN on the tag index
EXPLAIN (ANALYZE, COSTS OFF, SUMMARY ON)
SELECT b.id FROM memory_blobs b
WHERE b.org_id = :'org' AND (b.project_id = :'p' OR (b.project_id IS NULL AND b.id IN (
  SELECT t.blob_id FROM memory_blob_tags t WHERE t.tag_id = :'p')))
  AND b.fts @@ plainto_tsquery('simple', 'w17 w42')
ORDER BY ts_rank(b.fts, plainto_tsquery('simple', 'w17 w42')) DESC, b.id LIMIT 50;
\echo === OLD scalar
EXPLAIN (ANALYZE, COSTS OFF, SUMMARY ON)
SELECT b.id FROM memory_blobs b
WHERE b.org_id = :'org' AND b.project_id = :'p'
  AND b.fts @@ plainto_tsquery('simple', 'w17 w42')
ORDER BY ts_rank(b.fts, plainto_tsquery('simple', 'w17 w42')) DESC, b.id LIMIT 50;
