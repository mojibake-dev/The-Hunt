# The Hunt - research crawler for exposed provider credentials

What this is: a leak-research toolset. It scans public code for exposed AI
provider API keys, records where each one was found with full provenance,
and builds a running dataset for analysis and responsible disclosure. The
finding half runs against public indexes and GitHub's public push stream.
The testing half is **off by default** and turns on only for the
repositories and organizations named in an allow-list file, which ships
empty. Read the legal section at the end before running anything.

## How it fits together

One table, `providers.py`, drives everything:

1. **Find.** Each search source turns a provider's key patterns into
   queries. `firehose.py` adds the push stream: a live tail of GitHub's
   public events plus an hourly GH Archive sweep, so a leak is seen seconds
   after the commit instead of whenever an index catches up.
2. **Classify.** A key's shape names its provider.
3. **Ingest.** `dataset.py` folds every run's `keys_<ts>.json` into one
   sqlite database: keys, occurrences, repo metadata (stars, forks), and
   validity results, with aggregate views that carry no key material.
4. **Probe.** One small generation request shows whether the key returns a
   response, not only whether it authenticates. Default-deny, allow-list
   gated.

Add a provider by adding one entry to `providers.py`. Search, classification
and probing all follow from that entry.

| Provider | Key shape | Probe |
|---|---|---|
| OpenAI | `sk-proj-…T3BlbkFJ…`, plus `svcacct`, `admin`, service and legacy keys | chat completion |
| Anthropic | `sk-ant-api03-…AA`, `sk-ant-admin01-…AA` | message |
| OpenRouter | `sk-or-v1-` + 64 hex digits | chat completion |
| Groq | `gsk_` + 52 characters | chat completion |
| xAI | `xai-` + 80 characters | chat completion |
| DeepSeek | `sk-` + 32 lowercase characters | chat completion |
| Google Gemini | `AIzaSy` + 33 characters | generateContent |
| Hugging Face | `hf_` + 34 characters | whoami |
| Fireworks | `fw_` + 20 to 40 characters | chat completion |
| Cohere | 40 characters, on a line naming `cohere` or `CO_API_KEY` | chat |

Two limits on classification:

- A DeepSeek key is claimed only on a line that also says "deepseek", because
  other providers issue keys of the same shape.
- A Cohere key is never named from its shape alone. Pass `--provider cohere`.

A token starting with `sk-` that matches no provider is kept as `unclassified`.
The tester does not probe those.

### Placeholders are not keys

A string can have the right shape and no secret in it: `sk-proj-yyyy...`,
`AIzaSy` followed by zeros, `sk-proj-your_api_key_here`. Those are
placeholders in documentation and test fixtures, and on a real harvest they
are about a sixth of everything the patterns match. `providers.placeholder_reason()`
rejects a key-shaped string when its value is a pattern: a run of one
character, a digit or alphabet sequence, a placeholder phrase (`api_key`,
`your`, `test`, `example`, ...), or Shannon entropy below 3.5 bits per
character over the key body after its fixed prefix (random base62 is about
5.9; random hex, the OpenRouter alphabet, tops out near 4.0, which is why
the floor sits below that). Real keys pass; these do not:

```python
>>> providers.placeholder_reason("AIzaSy" + "0" * 33)
'repeated character run'
```

The filter runs where keys enter: `scan()` drops placeholders, `classify()`
returns None for them so the tester never probes one, and `dataset.py` skips
them on ingest, prunes them on `--prune-placeholders`, and removes any that
reached a database before the filter existed on every `--push`.

The patterns come from the gitleaks default config and trufflehog's detectors:
https://github.com/gitleaks/gitleaks/blob/master/config/gitleaks.toml and
https://github.com/trufflesecurity/trufflehog .

## Installation

```bash
pip install -r requirements.txt
gh auth login        # only for the GitHub source
```

Python 3.8 or later. Only the GitHub source needs more: a `gh` login.

## Searching

```bash
python3 search.py                                   # GitHub, OpenAI keys, every shard type
python3 search.py --providers all                   # every provider, GitHub
python3 search.py --source sourcegraph --providers groq xai
python3 search.py --source all --providers all      # everything
python3 search.py --list-shards                     # table of the shards a run would make
```

| Flag | Meaning |
|---|---|
| `--source github sourcegraph grepapp` | sources to search (default: `github`) |
| `--providers openai groq …` or `all` | providers to look for (default: `openai`) |
| `--shard-types language basic …` | only these shard types |
| `--max-shards N` | search only the first N shards |
| `--per-page`, `--max-pages-per-shard` | GitHub paging (100 and 10 by default) |
| `--count N` | results requested per shard from Sourcegraph (500) |
| `--delay S` | pause between shards (2 seconds) |
| `--output DIR`, `FILE.json` | where to write (default: current directory) |

Each run writes four files sharing one prefix:

- `keys_<ts>.json`: each key, its provider and every place it was found
- `keys_<ts>_keys.txt`: bare keys, one per line, the tester's input
- `keys_<ts>_classified.txt`: provider, key
- `keys_<ts>_stats.txt`: counts by provider, by source, and shards run

Keys are de-duplicated across sources and shards.

**If you used an earlier version:** results used to be named
`github_keys_sharded_*`. Point the tester at the new `_keys.txt` file:

```bash
python3 tester.py --file keys_<ts>_keys.txt
```

### Sources and their limits

| Source | Access | Limit |
|---|---|---|
| GitHub | `gh` login | at most 1,000 results per query and 10 search requests a minute |
| Sourcegraph | none, or `SRC_ACCESS_TOKEN` for an account | a fixed number of results per query (`--count`) |
| grep.app | none | one page of results per query, no paging |

- **GitHub.** The 1,000-result cap is why the search is split into shards:
  each literal key prefix is combined with language, extension, combination,
  filename, path and unfiltered queries. With one seed that is 64 shards. The
  default provider has three seeds, so 192.
- **Sourcegraph.** Every query includes `fork:yes archived:yes`, because
  Sourcegraph leaves forks and archived repositories out by default.
- **grep.app.** Its JSON API answers scripts with a bot challenge, which this
  tool does not get around. The MCP endpoint at `mcp.grep.app` is the route its
  owner publishes for programs, and that is what this tool calls.

A sweep of all providers on GitHub is about ten times the requests of an
OpenAI-only run, at 10 requests a minute. Select providers to keep a run short.

## The push stream: firehose.py

The search indexes lag by days and never see a leak that was force-pushed
away. The push stream closes that gap with two legs over the same registry:

```bash
python3 firehose.py --mode live    # daemon: tail api.github.com/events,
                                  # ETag-aware, budgeted, batches flush to the runs dir
python3 firehose.py --mode archive --hour 2026-12-28-00   # last complete hour by default
```

Both write ordinary `keys_<ts>.json` batches with sources `events` and
`gharchive`, so the dataset ingests them like any search run. The live leg
samples by design; the archive leg is the complete hourly backstop. Both
keep their commit fetches under `GITHUB_TOKEN`'s hourly rate budget.

## The dataset: dataset.py

Every batch folds into one sqlite database, idempotently:

```bash
python3 dataset.py runs/                        # ingest every keys_<ts>.json in runs/
python3 dataset.py runs/ --enrich 100           # stars/forks for the top 100 repos
python3 dataset.py runs/ --export aggregates.db # key-free views only, for dashboards
python3 dataset.py runs/ --push                  # shared research DB, libpq env vars
python3 dataset.py runs/ --results probe_results_detailed_<ts>.txt   # authorized runs only
```

The database carries the schema from the research plan: `keys`, `occurrences`
(every place a key was seen: source, repo, path, run), `repos` (stars,
forks), and `key_validity` (what an authorized tester run concluded, and
when). Exports and pushes carry aggregates only, never a raw key; a
provider-pattern scan runs over every view before anything leaves the
machine.

## What kind of exposure a key is

A key's shape says which provider issued it. Where it sits says what kind
of exposure it is, and that difference matters: a Firebase client key is
embedded in apps on purpose, a key in a test harness is a developer's own,
and the one in `.env` is the one that counts. `exposure.py` classifies every
occurrence from its path and context at ingest:

| Class | Signals | Keys (one real harvest) |
|---|---|---|
| `likely-live` | `.env`, `secrets/`, `config/`, `settings.py`, credentials | 9,673 |
| `firebase-client` | `firebase_options.dart`, `google-services.json` | 2,435 |
| `test-harness` | `test/`, `e2e/`, `*.spec.*`, fixtures | 1,672 |
| `template` | `.env.example`, `docs/`, `README` | 770 |
| `other` | nothing decisive | 18,436 |

Two more facts ride along. Forks collapse onto the repository they copy
(the top-repositories view counts by root, with the root's stars), so a
key pasted into 200 forks of one template is one leak, not 200. And where a
source knows the exposing commit's date (the firehose legs do; the search
indexes do not) the dataset records it, which is what makes "exposed
since" a query instead of a guess.

## Disclosure workflow: disclose.py

```bash
python3 disclose.py --open                                  # likely-live keys, by repository
python3 disclose.py --prepare --output advisories/          # one advisory per repository
python3 disclose.py --mark KEY_ID owner/repo notified --note "sent by hand"
python3 disclose.py --list
```

`--prepare` writes a per-repository advisory with masked keys, their
paths and exposure dates, and a contact taken from the repository's latest
commit or its owner. It never sends: sending to a person is a decision and
an act, and both stay with whoever makes them. `--mark` records what became
of it, and the dashboard's Disclosures panel reads that state.

## The allow list: testing is off by default

Testing is default-deny. Without an allow list, the tester runs nothing. With
one, two modes exist:

- `--dataset run1.json --allowlist allow.txt`: only keys whose originating
  repository or organization is on the list are tested. This is the mode for
  an authorized scope (your own repositories, your organization, an
  engagement).
- `--allowlist allow.txt --file keys.txt` or `--key`: direct mode, for keys
  you hold yourself. Off until the allow list contains a `direct:` line.

An allow list file:

```
# comments allowed
repo:owner/name      # one repository
org:owner            # every repository under this owner
user:owner           # the same
direct:              # allows testing keys you hold directly
*                    # every repository (wildcard; internal deployments)
```

A wildcard (`*`, also `repo:*` / `org:*` / `user:*`) admits every
repository: the tool for an internal deployment over its own holdings. It
does not open direct-key mode; `direct:` is its own line.

### The tester daemon: --watch

For deployments that want validation as part of the pipeline, the tester
runs persistently:

```bash
python3 tester.py --watch runs/ --allowlist allow.txt --db dataset.db
```

It scans the runs directory (`--interval`, 60s by default) and tests each
new `keys_*.json` batch as it lands, folds the outcomes into the dataset
(`--db`), so the valid-keys views move on their own, and re-tests
everything in scope weekly (`--sweep-days`). The same gate: with an empty
allow list every cycle runs on nothing, which is a normal cycle.

```bash
python3 tester.py --file keys_<ts>_keys.txt --allowlist allow.txt
python3 tester.py --file keys_<ts>_keys.txt --sequential --delay 2
python3 tester.py --key gsk_... --provider groq
python3 tester.py --file keys.txt --model openai=gpt-4o-mini --model groq=llama-3.1-8b-instant
```

| Flag | Meaning |
|---|---|
| `--file`, `--start`, `--limit` | which lines to test; lines are counted before classification |
| `--key`, `--provider` | test one key, optionally forcing its provider |
| `--model PROVIDER=MODEL` | replace the model used to probe a provider (repeatable) |
| `--workers N` or `--sequential` | parallel (10 workers) or one at a time |
| `--delay S` | pause between keys in sequential mode |
| `--output DIR` | where to write (default: `output/`) |

Each key gets one small generation request. The outcome decides the file:

| Outcome | Meaning | File |
|---|---|---|
| LIVE | a completion came back | `valid_keys_<ts>.txt` |
| AUTHENTICATED | the token is real (Hugging Face has no generation probe) | `valid_keys_<ts>.txt` |
| RESTRICTED | the key is real but produced nothing: quota, billing, scopes, region, rate limit | `valid_keys_restricted_<ts>.txt` |
| INVALID | the provider rejected the key with 401. This includes keys that were once real and are now deleted or disabled | none |
| INCONCLUSIVE | network or server error, or the probe model was rejected | `valid_keys_inconclusive_<ts>.txt` |

Every key tested is also written to `probe_results_detailed_<ts>.txt` with its
provider, outcome and the provider's message. Lines that match no provider are
written to `unclassified_keys_<ts>.txt` and are not tested.

**A RESTRICTED or INCONCLUSIVE result is not proof of a bad key.** A rejected
model is never reported as INVALID; pick another model with `--model` and
test again.

### Probe models

Each provider is probed with a small, cheap model named in `providers.py`:
`gpt-4o-mini`, `claude-haiku-4-5`, `llama-3.1-8b-instant`, `deepseek-flash`,
and so on. Providers retire models and the defaults can fall behind. When one
is rejected the outcome is INCONCLUSIVE with a `MODEL_UNAVAILABLE` reason.

## Tests

```bash
python3 -m unittest discover -s tests -t .
```

The tests use no network. Probes are sent to a local server that answers with
canned responses.

## Legal and ethical considerations

This tool is for educational and authorized security research purposes only.

- Only test keys you own or have explicit permission to test.
- Respect GitHub's Terms of Service and API rate limits.
- Follow responsible disclosure for any vulnerabilities found.
- Do not use for malicious purposes or unauthorized access.

GitHub's secret scanning with push protection blocks pushes of keys that match
its partner patterns, and reports them to the provider for revocation. What
remains findable is older commits, patterns outside that list, and content
that reached public repositories some other way.

## Rollback

`firehose.py` and `dataset.py` are additive: deleting both files, `db/` and
`output/dataset.db`, returns the tree to the search-and-test-only version.
`search.py`, `tester.py` and the sources replaced earlier versions; `git
restore` them from the history if needed. Do not run `git clean -x`. `output/`
is ignored by git and would be deleted with it.
