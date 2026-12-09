\set ON_ERROR_STOP 1
CREATE TEMP TABLE ids(org uuid, ps uuid[]);
INSERT INTO ids VALUES (:'org'::uuid, (:'ps')::uuid[]);
CREATE TEMP TABLE seed AS
SELECT gen_random_uuid() AS id, g AS i,
       (SELECT org FROM ids) AS org,
       (SELECT ps[1 + (g % 10)] FROM ids) AS proj,
       CASE WHEN g % 5 < 2 THEN 'scalar' WHEN g % 5 < 4 THEN 'tag' ELSE 'none' END AS shape
FROM generate_series(1, 20000) g;
INSERT INTO memory_blobs (id, org_id, project_id, namespace, tier, text, fts_language, model_id, dim, embedding)
SELECT s.id, s.org, CASE WHEN s.shape = 'scalar' THEN s.proj END, 'agent', 'hot',
       (SELECT string_agg('w' || (1 + floor(random() * 500))::int, ' ') FROM generate_series(1, 30) WHERE s.i > 0),
       'simple', 'fake-embed', 1024,
       (SELECT array_agg(random() - 0.5)::vector FROM generate_series(1, 1024) WHERE s.i > 0)
FROM seed s;
INSERT INTO memory_blob_tags (blob_id, org_id, tag_id)
SELECT id, org, proj FROM seed WHERE shape = 'tag';
ANALYZE memory_blobs;
ANALYZE memory_blob_tags;
SELECT shape, count(*) FROM seed GROUP BY shape;
