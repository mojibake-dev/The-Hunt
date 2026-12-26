# Analytics for Grafana

`research-crawler-dashboard.json` is the dashboard as code: five panels over
the dataset tables and views. The queries are portable SQL; the only thing to
bind is the datasource.

The dataset is sqlite, built by `dataset.py` from crawler outputs:

    python3 dataset.py --db dataset.db <runs dir or files> [--enrich 150]

Tables: `keys` (key, platform, first_seen, last_seen), `occurrences` (source,
repo, path, run, found_at), `repos` (stars, forks, language). Views:
`v_by_platform`, `v_by_source`, `v_top_repos`, `v_runs`.

The analytics target is the shared research database, read by Grafana
through a read-only, views-only role. `dataset.py` pushes the six key-free
aggregates into it; the connection comes from populated variables, never
from literals in this repo, and the variable names are set by the
deployment, not by this file. Until that push is wired, the sqlite export
(`dataset.py --export`) remains the local fallback with the same six
tables and the same guarantee: no raw key column, verified by running the
provider detection patterns over every cell.

One standing constraint: this dataset holds other people's exposed keys. The
dashboard serves aggregate views only; no panel lists keys or key prefixes,
and the datasource should be read-only behind the IDM.
