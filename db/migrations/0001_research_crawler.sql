-- 0001: base tables and key-free views for the research crawler project.
-- Idempotent: safe to re-run on every deploy. Applied in order by the
-- deploy pipeline and tracked in keysearch_schema_migrations.
--
-- Roles: keysearch_rw writes these tables (this migration runs as it,
-- so it owns the views it creates); grafana_ro gets SELECT on the
-- keysearch_v_* views only, never a base table, so the key-free
-- guarantee is enforced by grants, not by panel choice.

CREATE TABLE IF NOT EXISTS keysearch_schema_migrations (
    id          INTEGER PRIMARY KEY,
    applied_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS keysearch_keys (
    key_id      INTEGER PRIMARY KEY,
    key         TEXT UNIQUE NOT NULL,
    platform    TEXT NOT NULL,
    first_seen  TEXT NOT NULL,
    last_seen   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS keysearch_occurrences (
    occ_id      BIGSERIAL PRIMARY KEY,
    key_id      INTEGER NOT NULL REFERENCES keysearch_keys (key_id),
    source      TEXT NOT NULL,
    repo        TEXT NOT NULL,
    path        TEXT NOT NULL,
    run         TEXT NOT NULL,
    found_at    TEXT NOT NULL,
    UNIQUE (key_id, source, repo, path, run)
);

CREATE TABLE IF NOT EXISTS keysearch_repos (
    repo        TEXT PRIMARY KEY,
    stars       INTEGER,
    forks       INTEGER,
    language    TEXT,
    pushed_at   TEXT,
    fetched_at  TEXT
);

CREATE TABLE IF NOT EXISTS keysearch_key_validity (
    key_id      INTEGER NOT NULL REFERENCES keysearch_keys (key_id),
    outcome     TEXT NOT NULL,
    checked_at  TEXT NOT NULL,
    UNIQUE (key_id, checked_at)
);

-- The key-free aggregates Grafana reads, granted to grafana_ro below.
CREATE OR REPLACE VIEW keysearch_v_validity AS
    SELECT DISTINCT ON (o.key_id) o.key_id, k.platform, o.outcome, o.checked_at
    FROM keysearch_key_validity o
    JOIN keysearch_keys k ON k.key_id = o.key_id
    ORDER BY o.key_id, o.checked_at DESC;

CREATE OR REPLACE VIEW keysearch_v_by_platform AS
    SELECT platform, COUNT(*) AS keys FROM keysearch_keys
    GROUP BY platform ORDER BY keys DESC;

CREATE OR REPLACE VIEW keysearch_v_by_source AS
    SELECT source, COUNT(*) AS occurrences FROM keysearch_occurrences
    GROUP BY source;

CREATE OR REPLACE VIEW keysearch_v_runs AS
    SELECT run, COUNT(DISTINCT key_id) AS keys, MIN(found_at) AS ran_at
    FROM keysearch_occurrences GROUP BY run;

CREATE OR REPLACE VIEW keysearch_v_top_repos AS
    SELECT o.repo, COUNT(DISTINCT o.key_id) AS keys, r.stars, r.forks
    FROM keysearch_occurrences o
    LEFT JOIN keysearch_repos r ON r.repo = o.repo
    GROUP BY o.repo, r.stars, r.forks;

CREATE OR REPLACE VIEW keysearch_v_repo_star_buckets AS
    SELECT CASE WHEN r.stars IS NULL THEN 'unknown'
                WHEN r.stars >= 1000 THEN '1k+'
                WHEN r.stars >= 100 THEN '100-1k'
                WHEN r.stars >= 10  THEN '10-100'
                ELSE '0-10' END AS bucket,
           COUNT(DISTINCT o.repo) AS repos
    FROM keysearch_occurrences o
    LEFT JOIN keysearch_repos r ON r.repo = o.repo
    GROUP BY bucket;

CREATE OR REPLACE VIEW keysearch_v_totals AS
    SELECT (SELECT COUNT(*) FROM keysearch_keys) AS keys,
           (SELECT COUNT(*) FROM keysearch_occurrences) AS occurrences,
           (SELECT COUNT(*) FROM keysearch_repos WHERE stars IS NOT NULL) AS repos_enriched,
           -- 0 until an allow-list-gated tester run produces results, by design
           -- latest outcome per key: a key that stopped working is not valid
           (SELECT COUNT(*) FROM keysearch_v_validity
            WHERE outcome IN ('LIVE', 'AUTHENTICATED')) AS valid_keys;

-- The read boundary: grafana_ro may read the aggregates above, nothing
-- else. Idempotent, runs as the owner of the views.
GRANT SELECT ON keysearch_v_by_platform, keysearch_v_by_source, keysearch_v_runs,
    keysearch_v_top_repos, keysearch_v_repo_star_buckets, keysearch_v_totals,
    keysearch_v_validity TO grafana_ro;
