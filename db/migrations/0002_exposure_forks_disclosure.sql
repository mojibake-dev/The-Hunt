-- 0002: exposure classes, fork lineage, commit times, disclosures.
-- Idempotent: safe to re-run on every deploy. Applied after 0001.
--
-- What a key is (platform) was always known. This adds what kind of
-- exposure it is, whether its repository is a copy of another, when the
-- exposing commit was made, and what became of the disclosure.

INSERT INTO keysearch_schema_migrations (id) VALUES (2) ON CONFLICT DO NOTHING;

ALTER TABLE keysearch_occurrences ADD COLUMN IF NOT EXISTS exposure_class TEXT;
ALTER TABLE keysearch_occurrences ADD COLUMN IF NOT EXISTS committed_at TIMESTAMPTZ;
ALTER TABLE keysearch_repos ADD COLUMN IF NOT EXISTS is_fork BOOLEAN;
ALTER TABLE keysearch_repos ADD COLUMN IF NOT EXISTS fork_of TEXT;

CREATE TABLE IF NOT EXISTS keysearch_disclosures (
    key_id      INTEGER NOT NULL REFERENCES keysearch_keys (key_id),
    repo        TEXT NOT NULL,
    state       TEXT NOT NULL DEFAULT 'open',
    notified_at TIMESTAMPTZ,
    fixed_at    TIMESTAMPTZ,
    note        TEXT,
    UNIQUE (key_id, repo)
);

-- How the key is exposed, by class and platform.
CREATE OR REPLACE VIEW keysearch_v_exposure AS
    SELECT o.exposure_class, k.platform, COUNT(DISTINCT o.key_id) AS keys
    FROM keysearch_occurrences o JOIN keysearch_keys k ON k.key_id = o.key_id
    GROUP BY o.exposure_class, k.platform ORDER BY keys DESC;

-- How long keys have been public, by the exposing commit's date.
CREATE OR REPLACE VIEW keysearch_v_exposure_age AS
    SELECT CASE WHEN o.committed_at IS NULL THEN 'unknown'
                WHEN now() - o.committed_at < interval '1 day' THEN '<1 day'
                WHEN now() - o.committed_at < interval '30 days' THEN '<30 days'
                WHEN now() - o.committed_at < interval '365 days' THEN '<1 year'
                ELSE 'older' END AS exposed_for,
           COUNT(DISTINCT o.key_id) AS keys
    FROM keysearch_occurrences o GROUP BY exposed_for;

-- Top repositories, with forks collapsed onto the repository they copy.
CREATE OR REPLACE VIEW keysearch_v_top_repos AS
    SELECT COALESCE(r.fork_of, o.repo) AS repo,
           COUNT(DISTINCT o.key_id) AS keys, rr.stars, rr.forks
    FROM keysearch_occurrences o
    LEFT JOIN keysearch_repos r ON r.repo = o.repo
    LEFT JOIN keysearch_repos rr ON rr.repo = COALESCE(r.fork_of, o.repo)
    GROUP BY COALESCE(r.fork_of, o.repo), rr.stars, rr.forks;

-- The state of every disclosure, per key and repository.
CREATE OR REPLACE VIEW keysearch_v_disclosure AS
    SELECT d.key_id, k.platform, o.exposure_class, d.repo, d.state, d.notified_at, d.fixed_at, d.note,
           MIN(o.committed_at) AS first_exposed
    FROM keysearch_disclosures d
    JOIN keysearch_keys k ON k.key_id = d.key_id
    LEFT JOIN keysearch_occurrences o ON o.key_id = d.key_id AND o.repo = d.repo
    GROUP BY d.key_id, k.platform, o.exposure_class, d.repo, d.state, d.notified_at, d.fixed_at, d.note;

GRANT SELECT ON keysearch_v_exposure, keysearch_v_exposure_age, keysearch_v_disclosure,
    keysearch_v_top_repos TO grafana_ro;
