# Research crawler install

This bundle is a rebrand of the keytheft PoC as a research crawler: it scans
public code indexes for exposed provider keys and records findings with
provenance. The key-testing half is **off by default** and turns on only for
repositories and organizations named in an allow list.

## What is in the bundle

    providers.py     the provider registry: patterns, search seeds, probes
    search.py         the crawler CLI (GitHub, Sourcegraph, grep.app)
    firehose.py      the push-stream collector (live events tail, hourly archive)
    dataset.py       the research dataset: ingest, enrich, export, push
    exposure.py       classifies how a key is exposed (path and context)
    disclose.py       prepares advisories and records their state; never sends
    tester.py         the key prober, allow-list gated
    allowlist.py      default-deny allow list logic
    ui.py             shared terminal output
    sources/          the three search sources
    tests/            95 offline unit tests
    allow.txt.example the allow list format
    requirements.txt  requests, rich

## Install

    python3 -m venv venv
    venv/bin/pip install -r requirements.txt
    venv/bin/python -m unittest discover -s tests -t .    # must print OK

No root, no system packages, no network beyond the searches themselves.

## Running the crawler (allowed always)

    venv/bin/python search.py --source github --providers openai --output runs/
    venv/bin/python search.py --source sourcegraph grepapp --providers all --output runs/

Results per run: keys_<ts>.json (full provenance), _keys.txt, _classified.txt,
_stats.txt. GitHub allows 10 search requests a minute; a full default sweep is
hours long.

## The push stream (firehose)

The search indexes lag days; the push stream sees a commit seconds after it
lands, before anything is force-pushed away. One entrypoint, two legs:

    firehose.py --mode live    tail the public events API continuously
                              (daemon; sampled by design, ETag-aware,
                              flushes batches into the runs directory)
    firehose.py --mode archive --hour 2026-12-25-05
                              scan one complete GH Archive hour, then exit
                              (default: the last complete hour)

Both need a GitHub token with no scopes (public data) in GITHUB_TOKEN. Both
write ordinary keys_<ts>.json batches, so the dataset ingests them like any
search run; sources are recorded as "events" and "gharchive". Live mode keeps
its commit fetches under the token's hourly rate budget.

## Testing keys (off until an allow list exists)

Copy allow.txt.example to allow.txt and name the repositories or organizations
that are in scope. Until it names something, the tester exits without testing.

    venv/bin/python tester.py --dataset runs/keys_<ts>.json --allowlist allow.txt
    venv/bin/python tester.py --key <key you hold> --allowlist allow.txt

The gate is part of the design. Do not deploy a build with it removed.

## The tester daemon (persistent, gated)

    venv/bin/python tester.py --watch runs/ --allowlist allow.txt --db runs/dataset.db

Watches the runs directory, tests each new batch as it lands, folds outcomes
into the dataset, and re-tests weekly. With an empty allow list it runs on
nothing and keeps watching. This is the command the rc.d service runs.

## Scheduling example (cron, every 6 hours, crawl only)

    0 */6 * * * cd /opt/research-crawler && venv/bin/python search.py --source github --providers all --max-pages-per-shard 5 --output runs/ >> runs/crawl.log 2>&1
