#!/usr/bin/env python3
"""Live collection from GitHub's push stream.

The search sources (search.py) poll indexes that lag by days and never see
a leak that was force-pushed away. This closes the gap with two legs over
the same fire: the public event stream, sampled seconds after each push,
and GH Archive's complete hourly dump, about an hour behind.

    firehose.py --mode live     tail api.github.com/events continuously
    firehose.py --mode archive  scan one complete GH Archive hour, then exit

Both write ordinary keys_<ts>.json batches into the runs directory, so
dataset.py ingests them exactly like a search run. Sources are recorded as
"events" and "gharchive". The tester stays inert: this only collects.

Sampling is by design. The events endpoint serves the most recent ~300
events, the firehose pushes far more than that, so live mode sees a
sample; the archive leg is the complete backstop. Commit-detail fetches
(the only authenticated calls) stay under the token's hourly rate budget.
"""

import argparse
import gzip
import io
import json
import os
import re
import time
from collections import deque
from datetime import datetime, timedelta, timezone

import requests

import providers
from search import add_hit, save_results
from sources import Hit, SourceUnavailable
from sources.github import get_github_token
from ui import console, print_info_panel

EVENTS_URL = "https://api.github.com/events"
ARCHIVE_URL = "https://data.gharchive.org/{hour}.json.gz"
COMMIT_URL = "https://api.github.com/repos/{repo}/commits/{sha}"
COMPARE_URL = "https://api.github.com/repos/{repo}/compare/{base}...{head}"
# A commit whose message or repository hints at configuration is more
# likely to carry a key than the average push; the archive leg spends
# its budget on those first.
MESSAGE_HINTS = re.compile(r"(?i)(api[_-]?key|secret|token|credential|\.env|config|firebase|"
                           r"openai|anthropic|gemini|password|login|auth|key)")
NO_COMMIT = "0" * 40

# Keep this much of the rate budget in reserve for events polls themselves.
RATE_RESERVE = 200
# How many event ids and commit shas to remember, so a re-delivered event
# or the same commit seen twice does not cost another fetch.
DEDUP_MEMORY = 10000


class StreamSource:
    """Just enough of a Source for add_hit, which only reads .name."""

    def __init__(self, name):
        self.name = name


EVENTS = StreamSource("events")
ARCHIVE = StreamSource("gharchive")


class Budget:
    """Spends API calls, never past the token's hourly allowance."""

    def __init__(self, limit, period=3600):
        self.limit = limit
        self.period = period
        self.spent = 0
        self.reset_at = time.time() + period

    def allow(self):
        if time.time() >= self.reset_at:
            self.reset_at = time.time() + self.period
            self.spent = 0
        return self.spent < self.limit

    def spend(self):
        self.spent += 1


def added_lines(patch: str) -> str:
    """The '+' side of a unified diff, headers excluded."""
    lines = [line[1:] for line in patch.splitlines()
             if line.startswith("+") and not line.startswith("+++")]
    return "\n".join(lines)


class Seen:
    """Bounded set of things already handled, oldest entry forgotten."""

    def __init__(self, capacity=DEDUP_MEMORY):
        self.capacity = capacity
        self.items = deque()
        self.seen = set()

    def already(self, item):
        if item in self.seen:
            return True
        self.seen.add(item)
        self.items.append(item)
        if len(self.items) > self.capacity:
            self.seen.discard(self.items.popleft())
        return False

    def __len__(self):
        return len(self.items)


def push_of(event):
    """(repo, [shas]) for a PushEvent, else None.

    Two shapes exist: the full one (GH Archive, some events payloads)
    lists payload.commits[].sha; the lean one (the live events API) gives
    only the pushed head sha, and the repo name at the top level."""
    if event.get("type") != "PushEvent":
        return None
    payload = event.get("payload") or {}
    repo = ((payload.get("repository") or {}).get("name")
            or (event.get("repo") or {}).get("name") or "")
    shas = [commit.get("sha") for commit in payload.get("commits") or []
            if commit.get("sha")]
    if not shas and payload.get("head"):
        shas = [payload["head"]]
    return (repo, shas) if repo and shas else None


def rest_of_push(session, repo, before, head, budget, headers):
    """The commits of a multi-commit push other than its head.

    The live events API names only the head; a leak in an earlier commit
    of the same push would otherwise be invisible until the archive
    caught it an hour later. One compare call lists them."""
    if not before or before == NO_COMMIT or not budget.allow():
        return []
    status, data, _ = fetch_json(session, COMPARE_URL.format(repo=repo, base=before, head=head), headers)
    budget.spend()
    if status != 200 or not data:
        return []
    return [commit.get("sha") for commit in data.get("commits") or [] if commit.get("sha")]


def push_priority(event) -> int:
    """Where in the archive budget a push should go: hints first."""
    payload = event.get("payload") or {}
    score = 0
    for commit in payload.get("commits") or []:
        if MESSAGE_HINTS.search(commit.get("message") or ""):
            score += 3
    stars = (payload.get("repository") or event.get("repo") or {}).get("stargazers_count")
    if stars and stars >= 100:
        score += 1
    return score


def fetch_json(session, url, headers):
    """One GET; returns (status, data, headers) and never raises."""
    try:
        response = session.get(url, headers=headers, timeout=30)
    except requests.RequestException as error:
        return 0, None, {"error": type(error).__name__}
    data = None
    if response.status_code == 200:
        try:
            data = response.json()
        except ValueError:
            data = None
    return response.status_code, data, response.headers


def scan_commit(findings, source, session, repo, sha, budget, headers):
    """Fetch one commit's files and scan the added lines."""
    if not budget.allow() or not repo or not sha:
        return False
    status, commit, _ = fetch_json(session, COMMIT_URL.format(repo=repo, sha=sha), headers)
    budget.spend()
    if status != 200 or not commit:
        return False
    committed_at = ((commit.get("commit") or {}).get("author") or {}).get("date")
    for entry in commit.get("files") or []:
        patch = entry.get("patch")
        if not patch:
            continue
        text = added_lines(patch)
        if text and providers.scan(text):
            add_hit(findings, source, Hit(repo, entry.get("filename", ""), text, committed_at))
    return True


def parse_hour(spec: str) -> str:
    """'YYYY-MM-DD-H' (or compact YYYYMMDDHH) to the archive's file stem."""
    spec = spec.strip()
    for fmt in ("%Y-%m-%d-%H", "%Y%m%d%H"):
        try:
            return datetime.strptime(spec, fmt).strftime("%Y-%m-%d-%H")
        except ValueError:
            continue
    raise SystemExit(f"bad --hour {spec!r}: use YYYY-MM-DD-H")


def last_complete_hour(now=None) -> str:
    now = now or datetime.now(timezone.utc)
    return (now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)).strftime("%Y-%m-%d-%H")


class Live:
    """The events tail: one poll per cycle, ETag and X-Poll-Interval aware."""

    def __init__(self, session, headers, output, state_path, flush_size, flush_interval):
        self.session = session
        self.headers = headers
        self.output = output
        self.state_path = state_path
        self.flush_size = flush_size
        self.flush_interval = flush_interval
        self.findings = {}
        self.stats = {"shards": {"events": 0}, "failed": {}}
        self.seen_events = Seen()
        self.seen_commits = Seen()
        self.etag = None
        self.poll_interval = 60
        self.last_flush = time.time()
        self.last_event_id = 0
        self.budget = Budget(4000)  # leave the 5000/hr token headroom
        self.load_state()

    def load_state(self):
        if not os.path.exists(self.state_path):
            return
        try:
            with open(self.state_path) as f:
                state = json.load(f)
            self.last_event_id = int(state.get("last_event_id") or 0)
        except (OSError, ValueError):
            pass

    def save_state(self):
        os.makedirs(os.path.dirname(self.state_path) or ".", exist_ok=True)
        with open(self.state_path, "w") as f:
            json.dump({"last_event_id": self.last_event_id}, f)

    def poll_once(self):
        headers = dict(self.headers)
        if self.etag:
            headers["If-None-Match"] = self.etag
        status, events, response_headers = fetch_json(self.session, EVENTS_URL, headers)
        if status == 304:
            return "not-modified"
        if status == 0:
            return "network"
        if status != 200 or events is None:
            return f"http-{status}"
        try:
            self.poll_interval = max(10, int(response_headers.get("X-Poll-Interval") or self.poll_interval))
        except ValueError:
            pass
        self.etag = response_headers.get("ETag") or self.etag
        pushes = scanned = 0
        for event in events:
            event_id = event.get("id")
            if not event_id or int(event_id) <= self.last_event_id or self.seen_events.already(event_id):
                continue
            self.last_event_id = max(self.last_event_id, int(event_id))
            push = push_of(event)
            if not push:
                continue
            pushes += 1
            repo, shas = push
            before = (event.get("payload") or {}).get("before")
            for sha in shas:
                if self.seen_commits.already((repo, sha)):
                    continue
                if scan_commit(self.findings, EVENTS, self.session, repo, sha,
                               self.budget, self.headers):
                    scanned += 1
            # the rest of a multi-commit push, so a leak in an earlier
            # commit of the push is not left to the hourly archive
            for sha in rest_of_push(self.session, repo, before, shas[-1], self.budget, self.headers):
                if self.seen_commits.already((repo, sha)):
                    continue
                if scan_commit(self.findings, EVENTS, self.session, repo, sha,
                               self.budget, self.headers):
                    scanned += 1
        self.stats["shards"]["events"] += 1
        self.save_state()   # every poll, not only on flush: a restart must not re-scan
        return {"events": len(events), "pushes": pushes, "scanned": scanned,
                "keys": len(self.findings), "budget": self.budget.spent}

    def flush_if_due(self, force=False):
        if not self.findings:
            return False
        due = (force or len(self.findings) >= self.flush_size or
               time.time() - self.last_flush >= self.flush_interval)
        if not due:
            return False
        paths = save_results(self.findings, self.stats, self.output)
        console.print(f"[green]flushed {len(self.findings)} keys -> {paths['json']}[/green]")
        self.findings = {}
        self.stats = {"shards": {"events": self.stats["shards"]["events"]}, "failed": {}}
        self.last_flush = time.time()
        self.save_state()
        return True

    def run(self):
        print_info_panel("Firehose live", {"Output": self.output, "State": self.state_path})
        while True:
            try:
                result = self.poll_once()
                if isinstance(result, dict):
                    console.print(f"[cyan]poll: {result}[/cyan]")
                self.flush_if_due()
            except KeyboardInterrupt:
                console.print("[red]stopping[/red]")
                self.flush_if_due(force=True)
                self.save_state()
                return 0
            except Exception as error:   # one bad poll must not end the daemon
                console.print(f"[red]poll failed: {type(error).__name__}: {str(error)[:120]}[/red]")
            time.sleep(self.poll_interval)


def archive_hour(spec, session, headers, output, max_commits, delay):
    """Scan one complete GH Archive hour, then exit. Returns keys found."""
    hour = parse_hour(spec) if spec else last_complete_hour()
    url = ARCHIVE_URL.format(hour=hour)
    print_info_panel("Firehose archive", {"Hour": hour, "Output": output})
    console.print(f"downloading {url}")
    try:
        response = session.get(url, timeout=300)
        response.raise_for_status()
    except requests.RequestException as error:
        console.print(f"[red]archive download failed: {type(error).__name__}[/red]")
        return 2
    findings = {}
    stats = {"shards": {"gharchive": 0}, "failed": {}}
    budget = Budget(max_commits)
    seen_commits = Seen()
    queued = []
    with gzip.GzipFile(fileobj=io.BytesIO(response.content)) as gz:
        for line in io.TextIOWrapper(gz, encoding="utf-8", errors="replace"):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            push = push_of(event)
            if push:
                queued.append((push_priority(event), push))
    # the budget goes to the pushes most likely to carry a key first
    queued.sort(key=lambda item: -item[0])
    for _, (repo, shas) in queued:
        if not budget.allow():
            break
        for sha in shas:
            if seen_commits.already((repo, sha)) or not budget.allow():
                continue
            scan_commit(findings, ARCHIVE, session, repo, sha, budget, headers)
            if delay:
                time.sleep(delay)
    pushes = len(queued)
    paths = save_results(findings, stats, output)
    console.print(f"[green]hour {hour}: {pushes} pushes, {budget.spent} commits scanned, "
                  f"{len(findings)} keys -> {paths['json']}[/green]")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Collect leaked keys from GitHub's push stream")
    parser.add_argument("--mode", choices=("live", "archive"), default="live",
                        help="live tails the events API; archive scans one GH Archive hour")
    parser.add_argument("--output", help="runs directory for keys_<ts>.json batches")
    parser.add_argument("--hour", help="archive mode: hour to scan, YYYY-MM-DD-H (default: last complete hour)")
    parser.add_argument("--max-commits", type=int, default=4000,
                        help="archive mode: commit fetches allowed (kept under the token budget)")
    parser.add_argument("--flush-size", type=int, default=200,
                        help="live mode: flush a batch after this many keys")
    parser.add_argument("--flush-interval", type=int, default=900,
                        help="live mode: flush a batch at least this often (seconds)")
    parser.add_argument("--state", help="live mode: state file path (default: <output>/firehose_state.json)")
    parser.add_argument("--delay", type=float, default=0.5,
                        help="archive mode: pause between commit fetches (seconds)")
    args = parser.parse_args(argv)

    output = args.output or "output/keytheft_run/"
    if not (os.path.isdir(output) or output.endswith(("/", os.sep))):
        return 2  # refuse to scatter batches outside the runs directory
    try:
        token = get_github_token()
    except SourceUnavailable as error:
        console.print(f"[red]{error}[/red]")
        return 2
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    session = requests.Session()

    if args.mode == "archive":
        return archive_hour(args.hour, session, headers, output,
                            args.max_commits, args.delay)
    state = args.state or os.path.join(output, "firehose_state.json")
    return Live(session, headers, output, state,
                args.flush_size, args.flush_interval).run()


if __name__ == "__main__":
    raise SystemExit(main())
