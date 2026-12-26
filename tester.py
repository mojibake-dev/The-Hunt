#!/usr/bin/env python3
"""Test whether AI provider keys actually return a response.

Each key is named by the provider registry (providers.py) and sent one minimal
generation request. A key that only authenticates is not counted the same as
one that produced a completion.

Outcome files, written to the output directory:

  valid_keys_<ts>.txt              LIVE (a completion came back) and AUTHENTICATED
  valid_keys_restricted_<ts>.txt   real key, no completion: quota, billing, scopes
  valid_keys_inconclusive_<ts>.txt network or server error, or the probe model was rejected
  unclassified_keys_<ts>.txt       lines that match no provider's key shape
  probe_results_detailed_<ts>.txt  every key tested, with provider, outcome and reason

With --watch, the tester runs persistently instead: it tests each new
keys_*.json batch as it lands in a runs directory, folds the outcomes into
the dataset database, and re-tests the dataset weekly. The allow list is
the same gate in every mode; with no repositories configured, every cycle
runs on nothing.
"""

import argparse
import json
import os
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed

import allowlist
import requests
from rich.progress import BarColumn, Progress, TextColumn

import providers
from providers import INCONCLUSIVE, INVALID, ProbeResult, UNCLASSIFIED
from ui import console, mask, print_info_panel, print_section

console_lock = threading.Lock()
_local = threading.local()


def thread_session() -> requests.Session:
    """One HTTP session per worker thread."""
    if not hasattr(_local, "session"):
        _local.session = requests.Session()
    return _local.session


def report(key: str, thread_id: int, result: ProbeResult):
    style = "green" if result.is_real else "red"
    with console_lock:
        console.print(f"[{style}][Thread {thread_id}] {mask(key)} ({result.provider}) "
                      f"-> {result.outcome}: {str(result.reason)[:90]}[/{style}]")


def check_api_key(api_key: str, thread_id: int = 0, provider=None, model: str = None,
                  session=None) -> ProbeResult:
    """Probe one key. ``provider`` forces a provider; by default the key's shape decides."""
    key = providers.normalize_key(api_key)
    placeholder = providers.placeholder_reason(key)
    provider = None if placeholder else (provider or providers.classify(key))
    if placeholder:
        result = ProbeResult(UNCLASSIFIED, INVALID, f"SKIPPED: placeholder ({placeholder})")
    elif not provider:
        result = ProbeResult(UNCLASSIFIED, INVALID, "SKIPPED: not the shape of any known provider key")
    else:
        result = providers.probe(key, provider, model=model, session=session or thread_session())
    report(key, thread_id, result)
    return result


def test_key_wrapper(item):
    key, thread_id, provider, model = item
    return key, check_api_key(key, thread_id, provider, model)


def read_keys(file_path: str) -> list:
    """Every non-empty line, so --start and --limit count the same lines as before."""
    with open(file_path, "r") as f:
        return [line.strip() for line in f if line.strip()]


def slice_keys(keys, start: int, limit) -> list:
    end = len(keys) if limit is None else min(start + limit, len(keys))
    return keys[start:end]


def run_parallel(items, max_workers: int) -> list:
    results = []
    with Progress(TextColumn("[progress.description]{task.description}"), BarColumn(), console=console) as progress:
        task = progress.add_task("Testing keys...", total=len(items))
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {executor.submit(test_key_wrapper, item): item[0] for item in items}
            for future in as_completed(futures):
                key = futures[future]
                try:
                    results.append(future.result())
                except Exception as error:  # a probe never raises; keep the other keys going
                    results.append((key, ProbeResult(UNCLASSIFIED, INCONCLUSIVE, f"EXCEPTION: {type(error).__name__}")))
                progress.advance(task, 1)
    return results


def run_sequential(items, delay: float) -> list:
    results = []
    with Progress(TextColumn("[progress.description]{task.description}"), BarColumn(), console=console) as progress:
        task = progress.add_task("Testing keys...", total=len(items))
        for index, item in enumerate(items):
            progress.update(task, description=f"Testing key {index + 1}/{len(items)}")
            results.append(test_key_wrapper(item))
            progress.advance(task, 1)
            if index < len(items) - 1 and delay > 0:
                time.sleep(delay)
    return results


def group_by_outcome(results) -> dict:
    """Keys grouped by outcome. LIVE and AUTHENTICATED share the valid_keys file."""
    groups = defaultdict(list)
    for key, result in results:
        if result.outcome in providers.OUTCOME_FILES:  # INVALID keys are written nowhere
            groups[providers.OUTCOME_FILES[result.outcome]].append(key)
    return groups


def write_results(results, unclassified: list, output_dir: str) -> dict:
    """Write one file per outcome, the unrecognized lines, and a detailed log."""
    os.makedirs(output_dir, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    paths = {}
    if unclassified:
        path = os.path.join(output_dir, f"unclassified_keys_{stamp}.txt")
        with open(path, "w") as f:
            f.writelines(key + "\n" for key in unclassified)
        paths["unclassified_keys"] = path
    for stem, keys in group_by_outcome(results).items():
        path = os.path.join(output_dir, f"{stem}_{stamp}.txt")
        with open(path, "w") as f:
            f.writelines(key + "\n" for key in keys)
        paths[stem] = path
    detailed = os.path.join(output_dir, f"probe_results_detailed_{stamp}.txt")
    with open(detailed, "w") as f:
        for key, result in results:
            f.write(f"Key: {key}\nProvider: {result.provider}\nOutcome: {result.outcome}\n"
                    f"Reason: {result.reason}\n" + "-" * 80 + "\n")
    paths["probe_results_detailed"] = detailed
    return paths


def parse_models(values) -> dict:
    """['openai=gpt-x', 'groq=m'] -> {'openai': 'gpt-x', ...}"""
    models = {}
    for value in values or []:
        if "=" not in value:
            raise SystemExit(f"--model expects provider=model, got {value!r}")
        name, model = value.split("=", 1)
        models[name] = model
    return models


def keys_from_dataset(path, allow, forced=None, models=None):
    """Keys from a search results JSON, kept only when found in an allow-listed repository."""
    with open(path) as f:
        records = json.load(f)
    items, unclassified, denied, seen = [], [], 0, set()
    for record in records:
        key = record.get("key") or ""
        if not key or key in seen:
            continue
        seen.add(key)
        if not any(allow.allows_repo(o.get("repo", "")) for o in record.get("occurrences", [])):
            denied += 1
            continue
        label = record.get("provider", "")
        provider = (forced or (providers.get_provider(label) if label in providers.PROVIDER_IDS else None)
                    or providers.classify(key))
        if provider:
            items.append((key, 0, provider, (models or {}).get(provider.id)))
        else:
            unclassified.append(key)
    return items, unclassified, denied


def keys_from_database(db_path, allow, forced=None, models=None):
    """Every key in the dataset found in an allow-listed repository, for sweeps."""
    import dataset
    conn = dataset.connect(db_path)
    rows = conn.execute(
        "SELECT k.key, k.platform, o.repo FROM keys k JOIN occurrences o ON o.key_id = k.key_id").fetchall()
    conn.close()
    found = {}
    for key, platform, repo in rows:
        if key:
            found.setdefault(key, (platform, set()))[1].add(repo or "")
    items = []
    for key, (platform, repos) in found.items():
        if not any(allow.allows_repo(repo) for repo in repos):
            continue
        provider = (forced or (providers.get_provider(platform) if platform in providers.PROVIDER_IDS else None)
                    or providers.classify(key))
        if provider:
            items.append((key, 0, provider, (models or {}).get(provider.id)))
    return items


WATCH_INTERVAL = 60          # seconds between runs-dir scans
WATCH_SWEEP_PERIOD = 7 * 24 * 3600   # the weekly re-test


def run_and_write(items, unclassified, output, sequential, workers, delay):
    """Probe a list of items and write the outcome files. Returns (results, counts, paths)."""
    if sequential:
        results = run_sequential([(key, i, p, m) for i, (key, _, p, m) in enumerate(items)], delay)
    else:
        results = run_parallel([(key, i % workers, p, m) for i, (key, _, p, m) in enumerate(items)],
                               max_workers=workers)
    counts = defaultdict(int)
    for _, result in results:
        counts[result.outcome] += 1
    paths = write_results(results, unclassified, output)
    return results, counts, paths


class Watch:
    """The persistent tester: new batches are tested as they land, the whole
    dataset is re-tested once a week. The allow list is the same gate as
    everywhere else: with no configured repositories each cycle runs on
    nothing, which is a normal cycle, not an error."""

    def __init__(self, runs_dir, allow, output, db=None, state_path=None, forced=None,
                 models=None, workers=10, sequential=False, delay=1.0,
                 interval=WATCH_INTERVAL, sweep_period=WATCH_SWEEP_PERIOD):
        self.runs_dir = runs_dir
        self.allow = allow
        self.output = output
        self.db = db
        self.state_path = state_path or os.path.join(output, "watch_state.json")
        self.forced = forced
        self.models = models or {}
        self.workers = workers
        self.sequential = sequential
        self.delay = delay
        self.interval = interval
        self.sweep_period = sweep_period
        self.processed = {}
        self.last_sweep = 0.0
        self.load_state()

    def load_state(self):
        if os.path.exists(self.state_path):
            try:
                with open(self.state_path) as f:
                    state = json.load(f)
                self.processed = {k: float(v) for k, v in state.get("processed", {}).items()}
                self.last_sweep = float(state.get("last_sweep") or 0)
            except (OSError, ValueError):
                pass

    def save_state(self):
        os.makedirs(os.path.dirname(self.state_path) or ".", exist_ok=True)
        with open(self.state_path, "w") as f:
            json.dump({"processed": self.processed, "last_sweep": self.last_sweep}, f)

    def new_batches(self):
        """keys_*.json batches in the runs dir not yet handled."""
        try:
            names = sorted(os.listdir(self.runs_dir))
        except OSError:
            return
        for name in names:
            if not (name.startswith("keys_") and name.endswith(".json")):
                continue
            path = os.path.join(self.runs_dir, name)
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                continue
            if self.processed.get(name) == mtime:
                continue
            yield path, name, mtime

    def ingest_results(self, detailed_path):
        """Fold a tester run's outcomes into the dataset database."""
        if not self.db:
            return False
        import dataset
        conn = dataset.connect(self.db)
        dataset.ingest_results(conn, detailed_path)
        conn.close()
        return True

    def test_items(self, items, unclassified, header):
        print_info_panel(header, {"Keys in scope": str(len(items))})
        results, counts, paths = run_and_write(items, unclassified, self.output,
                                               self.sequential, self.workers, self.delay)
        console.print(f"[green]tested {len(results)}: "
                      f"{ {k: str(v) for k, v in sorted(counts.items())} }[/green]")
        if "probe_results_detailed" in paths:
            self.ingest_results(paths["probe_results_detailed"])
        return results

    def cycle(self):
        """One pass: test every newly landed batch. Returns (batches, tested)."""
        batches = tested = 0
        for path, name, mtime in self.new_batches():
            batches += 1
            items, unclassified, denied = keys_from_dataset(path, self.allow, self.forced, self.models)
            if not items:
                console.print(f"[yellow]cycle: nothing in scope in {name} "
                              f"({denied} denied by the allow list); the tester runs on nothing[/yellow]")
            else:
                tested += len(self.test_items(items, unclassified, f"Batch {name}"))
            self.processed[name] = mtime
            self.save_state()
        return batches, tested

    def sweep(self):
        """The weekly re-test of every allow-listed key in the dataset."""
        if not self.db or not os.path.exists(self.db):
            console.print("[yellow]sweep: no dataset database yet; nothing to re-test[/yellow]")
            self.last_sweep = time.time()
            self.save_state()
            return 0
        items = keys_from_database(self.db, self.allow, self.forced, self.models)
        if not items:
            console.print("[yellow]sweep: no keys in scope in the dataset; nothing to re-test[/yellow]")
        else:
            self.test_items(items, [], "Weekly sweep")
        self.last_sweep = time.time()
        self.save_state()
        return len(items)

    def run(self):
        print_info_panel("Tester watch", {"Runs directory": self.runs_dir, "Output": self.output,
                                          "Database": self.db or "none (results not ingested)",
                                          "Allow list": self.allow.path or "none",
                                          "Sweep": "weekly", "Interval": f"{self.interval}s"})
        self.cycle()   # one pass before the first sleep, so startup is a test
        while True:
            try:
                time.sleep(self.interval)
                self.cycle()
                if time.time() - self.last_sweep >= self.sweep_period:
                    self.sweep()
            except KeyboardInterrupt:
                console.print("[red]stopping[/red]")
                return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Test AI provider keys from a file")
    parser.add_argument("--file", "-f", default="keys.txt", help="File of keys, one per line")
    parser.add_argument("--dataset", help="Search results JSON; only keys found in allow-listed repositories are tested")
    parser.add_argument("--allowlist", help="Allow list file. Without one, nothing is tested")
    parser.add_argument("--start", "-s", type=int, default=0, help="Start testing from this line (0-based)")
    parser.add_argument("--limit", "-l", type=int, help="Maximum number of keys to test")
    parser.add_argument("--delay", "-d", type=float, default=1.0, help="Delay in seconds between calls (sequential mode only)")
    parser.add_argument("--key", "-k", help="Test a single key instead of reading from a file")
    parser.add_argument("--provider", "-p", choices=providers.PROVIDER_IDS,
                        help="Force the provider of every key, when the shape alone cannot say")
    parser.add_argument("--model", "-m", action="append", metavar="PROVIDER=MODEL",
                        help="Use this model to probe a provider (repeatable)")
    parser.add_argument("--output", "-o", default="output/", help="Output directory (default: output/)")
    parser.add_argument("--workers", "-w", type=int, default=10, help="Number of parallel workers (default: 10)")
    parser.add_argument("--sequential", action="store_true", help="Test one at a time (useful for rate limit testing)")
    parser.add_argument("--watch", metavar="RUNS_DIR",
                        help="Persistent mode: watch a runs directory, test each new keys_*.json batch as it lands")
    parser.add_argument("--db", default="dataset.db", help="Dataset sqlite database (default: dataset.db)")
    parser.add_argument("--interval", type=int, default=WATCH_INTERVAL,
                        help="Watch mode: seconds between runs-directory scans (default: 60)")
    parser.add_argument("--sweep-days", type=int, default=7,
                        help="Watch mode: re-test the dataset every N days (default: 7)")
    parser.add_argument("--watch-state", dest="watch_state",
                        help="Watch mode: state file path (default: <output>/watch_state.json)")
    args = parser.parse_args(argv)

    models = parse_models(args.model)
    forced = providers.get_provider(args.provider) if args.provider else None
    print_section("AI PROVIDER KEY TESTER")

    if not args.allowlist:
        console.print("[red]Default-deny: no allow list given. Testing is off until --allowlist names what may run.[/red]")
        return 2
    try:
        allow = allowlist.AllowList.load(args.allowlist)
    except (OSError, ValueError) as error:
        console.print(f"[red]Allow list error: {error}[/red]")
        return 2
    print_info_panel("Allow list", allow.describe())

    if args.watch:
        watch = Watch(args.watch, allow, args.output, db=args.db,
                      state_path=args.watch_state, forced=forced, models=models,
                      workers=args.workers, sequential=args.sequential, delay=args.delay,
                      interval=args.interval, sweep_period=args.sweep_days * 24 * 3600)
        return watch.run()

    if args.dataset:
        if not os.path.exists(args.dataset):
            console.print(f"[red]Error: Dataset not found: {args.dataset}[/red]")
            return 1
        items, unclassified, denied = keys_from_dataset(args.dataset, allow, forced, models)
        print_info_panel("Dataset", {"File": args.dataset, "Keys allowed": str(len(items)),
                                     "Denied by allow list": str(denied),
                                     "Not recognized": str(len(unclassified))})
        if not items:
            console.print("[yellow]No keys from allow-listed repositories in that dataset[/yellow]")
            return 1
    elif args.key:
        if not allow.direct:
            console.print("[red]Direct key mode is off. Add a 'direct:' line to the allow list to use --key or --file.[/red]")
            return 2
        print_info_panel("Single key test", {"Key": mask(args.key), "Provider": args.provider or "from key shape"})
        provider = forced or providers.classify(args.key)
        result = check_api_key(args.key, provider=provider, model=models.get(provider.id) if provider else None)
        print_info_panel("Test result", {"Outcome": result.outcome, "Reason": result.reason})
        return 0 if result.is_real else 1
    else:
        if not allow.direct:
            console.print("[red]Direct key mode is off. Add a 'direct:' line to the allow list to use --key or --file.[/red]")
            return 2
        if not os.path.exists(args.file):
            console.print(f"[red]Error: File not found: {args.file}[/red]")
            return 1
        all_keys = read_keys(args.file)
        keys = slice_keys(all_keys, args.start, args.limit)
        print_info_panel("File information", {"File path": args.file, "Keys in file": str(len(all_keys)),
                                              "Keys to test": str(len(keys))})
        items, unclassified = [], []
        for line in keys:
            provider = forced or providers.classify(line)
            if provider:
                items.append((line, 0, provider, models.get(provider.id)))
            else:
                unclassified.append(line)
    if unclassified:
        console.print(f"[yellow]{len(unclassified)} of {len(items) + len(unclassified)} keys match no known provider; they are not tested[/yellow]")
    if not items:
        return 1

    if args.sequential:
        console.print("[yellow]Using sequential mode[/yellow]")
        results = run_sequential([(key, i, provider, model) for i, (key, _, provider, model) in enumerate(items)], args.delay)
    else:
        console.print(f"[blue]Using parallel mode with {args.workers} workers[/blue]")
        results = run_parallel([(key, i % args.workers, provider, model)
                                for i, (key, _, provider, model) in enumerate(items)],
                               max_workers=args.workers)

    counts = defaultdict(int)
    for _, result in results:
        counts[result.outcome] += 1
    print_section("TEST RESULTS")
    print_info_panel("Summary", {"Keys tested": str(len(results)), **{k: str(v) for k, v in sorted(counts.items())},
                                 "Not recognized": str(len(unclassified))})
    paths = write_results(results, unclassified, args.output)
    print_info_panel("Files saved", paths)
    if counts[providers.LIVE]:
        console.print("\n[bold]Live keys (returned a completion):[/bold]")
        for key, result in results:
            if result.outcome == providers.LIVE:
                console.print(f"[green]{mask(key)} ({result.provider})[/green]  {result.reason[:70]}")
    print_section("TEST COMPLETE")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
