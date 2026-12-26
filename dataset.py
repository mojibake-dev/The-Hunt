#!/usr/bin/env python3
"""Build the analysis dataset (sqlite) from crawler run outputs.

Reads every keys_<ts>.json the crawler has written and upserts into one
sqlite database with the schema from the research plan:

    keys          key, platform, first_seen, last_seen
    occurrences   every place a key was seen: source, repo, path, run
    repos         per-repository metadata: stars, forks, language

Repo metadata is fetched from the GitHub API with a cap, since a big
dataset holds more repositories than one hour of API budget covers.
"""

import argparse
import glob
import json
import os
import sqlite3
import time
from datetime import datetime, timezone

import requests

import exposure
import providers
from sources.github import get_github_token
from ui import console

SCHEMA = """
CREATE TABLE IF NOT EXISTS keys (
    key_id INTEGER PRIMARY KEY,
    key TEXT UNIQUE NOT NULL,
    platform TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS occurrences (
    occ_id INTEGER PRIMARY KEY,
    key_id INTEGER NOT NULL REFERENCES keys,
    source TEXT NOT NULL,
    repo TEXT NOT NULL,
    path TEXT NOT NULL,
    run TEXT NOT NULL,
    found_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS repos (
    repo TEXT PRIMARY KEY,
    stars INTEGER, forks INTEGER, language TEXT,
    pushed_at TEXT, fetched_at TEXT,
    is_fork INTEGER, fork_of TEXT
);
CREATE TABLE IF NOT EXISTS disclosures (
    key_id INTEGER NOT NULL REFERENCES keys,
    repo TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'open',
    notified_at TEXT, fixed_at TEXT,
    note TEXT,
    UNIQUE (key_id, repo)
);
CREATE TABLE IF NOT EXISTS key_validity (
    key_id INTEGER NOT NULL REFERENCES keys,
    outcome TEXT NOT NULL,
    checked_at TEXT NOT NULL,
    UNIQUE (key_id, checked_at)
);
CREATE INDEX IF NOT EXISTS occ_key ON occurrences(key_id);
CREATE INDEX IF NOT EXISTS occ_repo ON occurrences(repo);

-- How the key is exposed, and where (forks collapse onto their root).
CREATE VIEW IF NOT EXISTS v_exposure AS
    SELECT exposure_class, platform, COUNT(DISTINCT o.key_id) AS keys
    FROM occurrences o JOIN keys k ON k.key_id = o.key_id
    GROUP BY exposure_class, platform ORDER BY keys DESC;
CREATE VIEW IF NOT EXISTS v_exposure_age AS
    SELECT CASE WHEN committed_at IS NULL THEN 'unknown'
                WHEN julianday('now') - julianday(committed_at) < 1 THEN '<1 day'
                WHEN julianday('now') - julianday(committed_at) < 30 THEN '<30 days'
                WHEN julianday('now') - julianday(committed_at) < 365 THEN '<1 year'
                ELSE 'older' END AS exposed_for,
           COUNT(DISTINCT key_id) AS keys
    FROM occurrences GROUP BY exposed_for;
CREATE VIEW IF NOT EXISTS v_top_repos AS
    SELECT COALESCE(r.fork_of, o.repo) AS repo, COUNT(DISTINCT o.key_id) AS keys,
           rr.stars, rr.forks
    FROM occurrences o
    LEFT JOIN repos r ON r.repo = o.repo
    LEFT JOIN repos rr ON rr.repo = COALESCE(r.fork_of, o.repo)
    GROUP BY COALESCE(r.fork_of, o.repo) ORDER BY keys DESC;
CREATE VIEW IF NOT EXISTS v_disclosure AS
    SELECT k.key_id, k.platform, o.exposure_class, d.repo, d.state, d.notified_at, d.fixed_at, d.note,
           MIN(o.committed_at) AS first_exposed
    FROM disclosures d
    JOIN keys k ON k.key_id = d.key_id
    LEFT JOIN occurrences o ON o.key_id = d.key_id AND o.repo = d.repo
    GROUP BY k.key_id, d.repo;
CREATE VIEW IF NOT EXISTS v_by_platform AS
    SELECT platform, COUNT(*) AS keys FROM keys GROUP BY platform ORDER BY keys DESC;
CREATE VIEW IF NOT EXISTS v_by_source AS
    SELECT source, COUNT(*) AS occurrences FROM occurrences GROUP BY source;
CREATE VIEW IF NOT EXISTS v_runs AS
    SELECT run, COUNT(DISTINCT key_id) AS keys, MIN(found_at) AS ran_at
    FROM occurrences GROUP BY run ORDER BY ran_at;
"""


def normalize_repo(name):
    name = (name or "").lower().strip("/")
    if name.startswith("github.com/"):
        name = name[len("github.com/"):]
    return name


NEW_COLUMNS = {("occurrences", "exposure_class"): "TEXT",
               ("occurrences", "committed_at"): "TEXT",
               ("repos", "is_fork"): "INTEGER",
               ("repos", "fork_of"): "TEXT"}


def _upgrade(conn):
    """Add columns that older datasets predate, then backfill what can be."""
    for (table, column), kind in NEW_COLUMNS.items():
        have = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
        if column not in have:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
    unclassified = conn.execute(
        "SELECT occ_id, path FROM occurrences WHERE exposure_class IS NULL OR exposure_class = ''").fetchall()
    for occ_id, path in unclassified:   # the same classifier ingest uses
        conn.execute("UPDATE occurrences SET exposure_class = ? WHERE occ_id = ?",
                     (exposure.exposure_class(path), occ_id))
    conn.commit()


def connect(db_path):
    conn = sqlite3.connect(db_path)
    conn.executescript(SCHEMA)
    # Older datasets may hold duplicate occurrence rows from repeated ingests.
    conn.execute("DELETE FROM occurrences WHERE occ_id NOT IN "
                 "(SELECT MAX(occ_id) FROM occurrences GROUP BY key_id, source, repo, path, run)")
    conn.commit()
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS occ_uniq "
                 "ON occurrences(key_id, source, repo, path, run)")
    _upgrade(conn)
    conn.commit()
    return conn


def ingest_run(conn, json_path):
    """One crawler output file into the dataset. Returns rows written."""
    run = os.path.basename(json_path)
    run_time = datetime.fromtimestamp(os.path.getmtime(json_path), timezone.utc).isoformat()
    written = 0
    with open(json_path) as f:
        records = json.load(f)
    for record in records:
        key = record.get("key") or ""
        platform = record.get("platform", record.get("provider", providers.UNCLASSIFIED))
        if not key:
            continue
        if providers.placeholder_reason(key):   # a pattern, not a secret
            continue
        row = conn.execute("SELECT key_id FROM keys WHERE key = ?", (key,)).fetchone()
        if row:
            key_id = row[0]
            conn.execute("UPDATE keys SET last_seen = MAX(last_seen, ?) WHERE key_id = ?",
                         (run_time, key_id))
        else:
            cur = conn.execute("INSERT INTO keys (key, platform, first_seen, last_seen) VALUES (?, ?, ?, ?)",
                               (key, platform, run_time, run_time))
            key_id = cur.lastrowid
        for occurrence in record.get("occurrences", []):
            repo = normalize_repo(occurrence.get("repo", ""))
            path = occurrence.get("path", "")
            conn.execute("INSERT INTO occurrences (key_id, source, repo, path, run, found_at, "
                         "exposure_class, committed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                         "ON CONFLICT DO NOTHING",
                         (key_id, occurrence.get("source", ""), repo, path, run, run_time,
                          exposure.exposure_class(path, occurrence.get("context", "")),
                          occurrence.get("committed_at")))
            written += 1
    conn.commit()
    return written


def prune_placeholders(conn):
    """Remove keys that are placeholders, with their occurrences and validity.
    Returns how many went."""
    doomed = [row[0] for row in conn.execute("SELECT key_id, key FROM keys")
              if providers.placeholder_reason(row[1])]
    for key_id in doomed:
        conn.execute("DELETE FROM occurrences WHERE key_id = ?", (key_id,))
        conn.execute("DELETE FROM key_validity WHERE key_id = ?", (key_id,))
        conn.execute("DELETE FROM keys WHERE key_id = ?", (key_id,))
    conn.commit()
    return len(doomed)


def enrich_repos(conn, token, limit, delay=0.5):
    """Fill stars/forks for repositories not yet in the repos table."""
    # A repository row counts as enriched only once it also knows whether
    # it is a fork, which the fork-collapsed views depend on.
    todo = [row[0] for row in conn.execute(
        "SELECT DISTINCT repo FROM occurrences o WHERE repo != '' "
        "AND NOT EXISTS (SELECT 1 FROM repos r WHERE r.repo = o.repo AND r.is_fork IS NOT NULL) "
        "ORDER BY (SELECT COUNT(DISTINCT key_id) FROM occurrences o2 WHERE o2.repo = o.repo) DESC "
        "LIMIT ?", (limit,))]
    if not todo:
        return 0
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    session = requests.Session()
    done = 0
    for repo in todo:
        if "/" not in repo:
            continue
        try:
            response = session.get(f"https://api.github.com/repos/{repo}", headers=headers, timeout=30)
            if response.status_code == 200:
                data = response.json()
                conn.execute("INSERT OR REPLACE INTO repos VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                             (repo, data.get("stargazers_count"), data.get("forks_count"),
                              data.get("language"), data.get("pushed_at"),
                              datetime.now(timezone.utc).isoformat(),
                              int(bool(data.get("fork"))),
                              (data.get("parent") or {}).get("full_name", "").lower() or None))
                conn.commit()
                done += 1
            elif response.status_code in (403, 429):
                console.print(f"[yellow]GitHub rate limited; stopping enrichment after {done} repos[/yellow]")
                break
            elif response.status_code == 404:
                conn.execute("INSERT OR REPLACE INTO repos VALUES (?, NULL, NULL, NULL, NULL, ?, 0, NULL)",
                             (repo, datetime.now(timezone.utc).isoformat()))
                conn.commit()
        except requests.RequestException:
            break
        if delay:
            time.sleep(delay)
    return done


def ingest_results(conn, path):
    """Record outcomes from a probe_results_detailed file.

    The tester that writes those files is allow-list gated, so this data
    only ever exists for authorized scope. The valid_keys counter in the
    export reads 0 until such a run happens; that is by design."""
    checked_at = datetime.fromtimestamp(os.path.getmtime(path), timezone.utc).isoformat()
    key, outcome = None, None
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line.startswith("Key: "):
                key = line[5:]
            elif line.startswith("Outcome: "):
                outcome = line[9:]
            elif line == "-" * 80 and key and outcome:
                row = conn.execute("SELECT key_id FROM keys WHERE key = ?", (key,)).fetchone()
                if row:
                    conn.execute("INSERT OR IGNORE INTO key_validity VALUES (?, ?, ?)",
                                 (row[0], outcome, checked_at))
                key, outcome = None, None
    conn.commit()


AGGREGATES = """
CREATE TABLE exportdb.keysearch_v_validity AS
    SELECT v.key_id, k.platform, v.outcome, v.checked_at FROM (
        SELECT key_id, outcome, checked_at FROM key_validity
        WHERE checked_at = (SELECT MAX(checked_at) FROM key_validity k2
                            WHERE k2.key_id = key_validity.key_id)) v
    JOIN keys k ON k.key_id = v.key_id;
CREATE TABLE exportdb.keysearch_v_by_platform AS
    SELECT platform, COUNT(*) AS keys FROM keys GROUP BY platform;
CREATE TABLE exportdb.keysearch_v_by_source AS
    SELECT source, COUNT(*) AS occurrences FROM occurrences GROUP BY source;
CREATE TABLE exportdb.keysearch_v_runs AS
    SELECT run, COUNT(DISTINCT key_id) AS keys, MIN(found_at) AS ran_at
    FROM occurrences GROUP BY run;
CREATE TABLE exportdb.keysearch_v_exposure AS
    SELECT exposure_class, platform, COUNT(DISTINCT o.key_id) AS keys
    FROM occurrences o JOIN keys k ON k.key_id = o.key_id
    GROUP BY exposure_class, platform ORDER BY keys DESC;
CREATE TABLE exportdb.keysearch_v_exposure_age AS
    SELECT CASE WHEN committed_at IS NULL THEN 'unknown'
                WHEN julianday('now') - julianday(committed_at) < 1 THEN '<1 day'
                WHEN julianday('now') - julianday(committed_at) < 30 THEN '<30 days'
                WHEN julianday('now') - julianday(committed_at) < 365 THEN '<1 year'
                ELSE 'older' END AS exposed_for,
           COUNT(DISTINCT key_id) AS keys
    FROM occurrences GROUP BY exposed_for;
CREATE TABLE exportdb.keysearch_v_disclosure AS
    SELECT k.key_id, k.platform, o.exposure_class, d.repo, d.state, d.notified_at, d.fixed_at, d.note,
           MIN(o.committed_at) AS first_exposed
    FROM disclosures d JOIN keys k ON k.key_id = d.key_id
    LEFT JOIN occurrences o ON o.key_id = d.key_id AND o.repo = d.repo
    GROUP BY k.key_id, d.repo;
CREATE TABLE exportdb.keysearch_v_top_repos AS
    SELECT COALESCE(r.fork_of, o.repo) AS repo, COUNT(DISTINCT o.key_id) AS keys, rr.stars, rr.forks
    FROM occurrences o
    LEFT JOIN repos r ON r.repo = o.repo
    LEFT JOIN repos rr ON rr.repo = COALESCE(r.fork_of, o.repo)
    GROUP BY COALESCE(r.fork_of, o.repo);
CREATE TABLE exportdb.keysearch_v_repo_star_buckets AS
    SELECT CASE WHEN r.stars IS NULL THEN 'unknown' WHEN r.stars >= 1000 THEN '1k+'
                WHEN r.stars >= 100 THEN '100-1k' WHEN r.stars >= 10 THEN '10-100'
                ELSE '0-10' END AS bucket,
           COUNT(DISTINCT o.repo) AS repos
    FROM occurrences o LEFT JOIN repos r ON r.repo = o.repo GROUP BY bucket;
CREATE TABLE exportdb.keysearch_v_totals AS
    SELECT (SELECT COUNT(*) FROM keys) AS keys,
           (SELECT COUNT(*) FROM occurrences) AS occurrences,
           (SELECT COUNT(*) FROM repos WHERE stars IS NOT NULL) AS repos_enriched,
           (SELECT COUNT(*) FROM keysearch_v_validity
            WHERE outcome IN ('LIVE', 'AUTHENTICATED')) AS valid_keys;
"""


def export_aggregates(conn, path):
    """Write an aggregates-only sqlite for the Grafana host.

    It contains no raw key column or table, so no panel or datasource
    query can surface a key even misconfigured. The full dataset, with
    raw keys for disclosure work, stays where it was collected."""
    if os.path.exists(path):
        os.remove(path)
    conn.execute("ATTACH DATABASE ? AS exportdb", (path,))
    conn.executescript(AGGREGATES)
    conn.commit()
    conn.execute("DETACH DATABASE exportdb")
    check = sqlite3.connect(path)
    for view in VIEW_NAMES:
        _verify_key_free(check.execute(f"SELECT * FROM {view}"), view)
    check.close()


VIEW_NAMES = ("keysearch_v_by_platform", "keysearch_v_by_source", "keysearch_v_runs",
              "keysearch_v_top_repos", "keysearch_v_repo_star_buckets", "keysearch_v_totals",
              "keysearch_v_validity", "keysearch_v_exposure", "keysearch_v_exposure_age",
              "keysearch_v_disclosure")


def _verify_key_free(rows, what):
    """Refuse to ship anything a provider pattern recognizes as a key."""
    for row in rows:
        for cell in row:
            if providers.scan(str(cell)):
                raise RuntimeError(f"{what} carries a key-shaped value; refusing to ship")


def push_dataset(conn):
    """Push the dataset into the shared research database (Postgres).

    The connection comes entirely from the libpq environment variables
    (PGHOST, PGPORT, PGDATABASE, PGUSER, PGPASSWORD); no value lives in
    this repo. psycopg2 is used when installed, psql otherwise; both read
    the same variables. The aggregate views are scanned with the provider
    patterns before anything is committed."""
    missing = [name for name in ("PGHOST", "PGDATABASE", "PGUSER") if not os.environ.get(name)]
    if missing:
        raise RuntimeError("push needs the libpq variables; missing: " + ", ".join(missing))
    keys = conn.execute("SELECT key_id, key, platform, first_seen, last_seen FROM keys").fetchall()
    occurrences = conn.execute(
        "SELECT key_id, source, repo, path, run, found_at, exposure_class, committed_at "
        "FROM occurrences").fetchall()
    repos = conn.execute("SELECT repo, stars, forks, language, pushed_at, fetched_at, is_fork, fork_of "
                         "FROM repos").fetchall()
    disclosures = conn.execute(
        "SELECT key_id, repo, state, notified_at, fixed_at, note FROM disclosures").fetchall()
    validity = conn.execute("SELECT key_id, outcome, checked_at FROM key_validity").fetchall()
    try:
        import psycopg2
    except ImportError:
        psycopg2 = None
    if psycopg2:
        _push_with_psycopg2((keys, occurrences, repos, disclosures, validity), psycopg2)
    else:
        _push_with_psql((keys, occurrences, repos, disclosures, validity))


def remote_placeholders(keys):
    """Keys in a fetched (key_id, key) list that are placeholders."""
    return [key for _, key in keys if providers.placeholder_reason(key)]


def _push_with_psycopg2(rows, psycopg2):
    keys, occurrences, repos, disclosures, validity = rows
    with psycopg2.connect("") as pg:  # libpq reads PG* from the environment
        with pg.cursor() as cur:
            cur.executemany(
                "INSERT INTO keysearch_keys (key_id, key, platform, first_seen, last_seen) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (key) DO UPDATE "
                "SET last_seen = GREATEST(keysearch_keys.last_seen, EXCLUDED.last_seen)", keys)
            cur.executemany(
                "INSERT INTO keysearch_occurrences (key_id, source, repo, path, run, found_at, "
                "exposure_class, committed_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT DO NOTHING", occurrences)
            cur.executemany(
                "INSERT INTO keysearch_repos (repo, stars, forks, language, pushed_at, fetched_at, "
                "is_fork, fork_of) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (repo) DO UPDATE SET "
                "stars = EXCLUDED.stars, forks = EXCLUDED.forks, language = EXCLUDED.language, "
                "pushed_at = EXCLUDED.pushed_at, fetched_at = EXCLUDED.fetched_at, "
                "is_fork = EXCLUDED.is_fork, fork_of = EXCLUDED.fork_of", repos)
            cur.executemany(
                "INSERT INTO keysearch_disclosures (key_id, repo, state, notified_at, fixed_at, note) "
                "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (key_id, repo) DO UPDATE SET "
                "state = EXCLUDED.state, notified_at = COALESCE(EXCLUDED.notified_at, keysearch_disclosures.notified_at), "
                "fixed_at = COALESCE(EXCLUDED.fixed_at, keysearch_disclosures.fixed_at), "
                "note = COALESCE(EXCLUDED.note, keysearch_disclosures.note)", disclosures)
            cur.executemany(
                "INSERT INTO keysearch_key_validity (key_id, outcome, checked_at) "
                "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING", validity)
            # a placeholder that reached the DB before the filter is removed
            cur.execute("SELECT key_id, key FROM keysearch_keys")
            doomed = [row[0] for row in cur.fetchall() if providers.placeholder_reason(row[1])]
            for key_id in doomed:
                for table in ("keysearch_occurrences", "keysearch_key_validity", "keysearch_keys"):
                    cur.execute(f"DELETE FROM {table} WHERE key_id = %s", (key_id,))
            for view in VIEW_NAMES:
                cur.execute(f"SELECT * FROM {view}")
                _verify_key_free(cur.fetchall(), view)
        pg.commit()


def _push_with_psql(rows):
    import subprocess

    def lit(value):
        return "NULL" if value is None else "'" + str(value).replace("'", "''") + "'"

    def script_for(table, sql, row):
        return sql.format(*[lit(cell) for cell in row])

    keys, occurrences, repos, disclosures, validity = rows
    statements = []
    for row in keys:
        statements.append(script_for(row, (
            "INSERT INTO keysearch_keys (key_id, key, platform, first_seen, last_seen) "
            "VALUES ({}, {}, {}, {}, {}) ON CONFLICT (key) DO UPDATE "
            "SET last_seen = GREATEST(keysearch_keys.last_seen, EXCLUDED.last_seen)")))
    for row in occurrences:
        statements.append(script_for(row, (
            "INSERT INTO keysearch_occurrences (key_id, source, repo, path, run, found_at, "
            "exposure_class, committed_at) VALUES ({}, {}, {}, {}, {}, {}, {}, {}) ON CONFLICT DO NOTHING")))
    for row in repos:
        statements.append(script_for(row, (
            "INSERT INTO keysearch_repos (repo, stars, forks, language, pushed_at, fetched_at, "
            "is_fork, fork_of) VALUES ({}, {}, {}, {}, {}, {}, {}, {}) ON CONFLICT (repo) DO UPDATE SET "
            "stars = EXCLUDED.stars, forks = EXCLUDED.forks, language = EXCLUDED.language, "
            "pushed_at = EXCLUDED.pushed_at, fetched_at = EXCLUDED.fetched_at, "
            "is_fork = EXCLUDED.is_fork, fork_of = EXCLUDED.fork_of")))
    for row in disclosures:
        statements.append(script_for(row, (
            "INSERT INTO keysearch_disclosures (key_id, repo, state, notified_at, fixed_at, note) "
            "VALUES ({}, {}, {}, {}, {}, {}) ON CONFLICT (key_id, repo) DO UPDATE SET state = EXCLUDED.state")))
    for row in validity:
        statements.append(script_for(row, (
            "INSERT INTO keysearch_key_validity (key_id, outcome, checked_at) "
            "VALUES ({}, {}, {}) ON CONFLICT DO NOTHING")))
    result = subprocess.run(["psql", "-v", "ON_ERROR_STOP=1", "-q"],
                            input="\n".join(statements), text=True, capture_output=True)
    if result.returncode != 0:
        raise RuntimeError(f"psql failed: {result.stderr[:200]}")
    # a placeholder that reached the DB before the filter is removed
    listed = subprocess.run(["psql", "-At", "-c", "SELECT key_id, key FROM keysearch_keys"],
                            text=True, capture_output=True)
    cleanup = []
    for line in listed.stdout.splitlines():
        key_id, _, key = line.partition("|")
        if providers.placeholder_reason(key):
            for table in ("keysearch_occurrences", "keysearch_key_validity", "keysearch_keys"):
                cleanup.append(f"DELETE FROM {table} WHERE key_id = {int(key_id)};")
    if cleanup:
        subprocess.run(["psql", "-v", "ON_ERROR_STOP=1", "-q"],
                       input="\n".join(cleanup), text=True, capture_output=True, check=True)
    for view in VIEW_NAMES:
        out = subprocess.run(["psql", "-At", "-c", f"SELECT * FROM {view}"],
                             text=True, capture_output=True)
        if out.returncode != 0:
            raise RuntimeError(f"psql failed reading {view}: {out.stderr[:200]}")
        _verify_key_free([line.split("|") for line in out.stdout.splitlines() if line], view)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Build the key analysis dataset from crawler outputs")
    parser.add_argument("--db", default="dataset.db", help="sqlite database (default: dataset.db)")
    parser.add_argument("runs", nargs="*", default=None, help="keys_*.json files or directories (default: output/keytheft_run/)")
    parser.add_argument("--enrich", type=int, default=0, metavar="N",
                        help="fetch stars/forks for the top N repositories not yet in the db")
    parser.add_argument("--export", metavar="PATH",
                        help="also write an aggregates-only sqlite (no raw keys) for Grafana")
    parser.add_argument("--push", action="store_true",
                        help="push the dataset into the research database (libpq environment variables)")
    parser.add_argument("--results", metavar="PATH",
                        help="ingest a probe_results_detailed file from an authorized tester run")
    parser.add_argument("--summary", action="store_true", help="print the dataset summary")
    parser.add_argument("--prune-placeholders", action="store_true",
                        help="remove placeholder keys (shape right, value a pattern) from the dataset")
    args = parser.parse_args(argv)

    paths = []
    for run in args.runs or ["output/keytheft_run/"]:
        if os.path.isdir(run):
            paths += sorted(glob.glob(os.path.join(run, "*.json")))
        else:
            paths.append(run)
    paths = [p for p in paths if not p.endswith("_stats.txt")]

    conn = connect(args.db)
    for path in paths:
        written = ingest_run(conn, path)
        console.print(f"[green]{os.path.basename(path)}: {written} occurrences[/green]")
    if args.prune_placeholders:
        gone = prune_placeholders(conn)
        console.print(f"[green]pruned {gone} placeholder keys[/green]")
    if args.results:
        ingest_results(conn, args.results)
        console.print(f"[green]ingested probe results from {args.results}[/green]")
    if args.enrich:
        done = enrich_repos(conn, get_github_token(), args.enrich)
        console.print(f"[green]enriched {done} repositories[/green]")
    if args.export:
        export_aggregates(conn, args.export)
        console.print(f"[green]aggregate export written to {args.export} (no raw keys)[/green]")
    if args.push:
        try:
            push_dataset(conn)
            console.print("[green]dataset pushed to the research database[/green]")
        except RuntimeError as error:
            console.print(f"[red]push failed: {error}[/red]")
            return 2

    if args.summary or True:
        for view, label in (("v_by_platform", "keys by platform"), ("v_by_source", "occurrences by source"),
                            ("v_runs", "runs"), ("v_top_repos", "top repositories")):
            console.print(f"[cyan]{label}[/cyan]")
            for row in conn.execute(f"SELECT * FROM {view} LIMIT 12"):
                console.print("  " + " | ".join(str(c) for c in row))
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
