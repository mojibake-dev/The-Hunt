#!/usr/bin/env python3
"""Search public code for AI provider keys.

A provider registry (providers.py) supplies the patterns. Each search source
turns them into queries; every result is scanned and deduplicated by key.
"""

import argparse
import json
import os
import time
from datetime import datetime

from rich.progress import BarColumn, Progress, TextColumn

import providers
from sources import SourceUnavailable
from sources.github import GitHubSource
from sources.grepapp import GrepAppSource
from sources.sourcegraph import SourcegraphSource
from ui import console, print_info_panel, print_section

SOURCES = {source.name: source for source in
           (GitHubSource(), SourcegraphSource(), GrepAppSource())}

MAX_OCCURRENCES = 20


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Search public code for AI provider keys")
    parser.add_argument("--source", nargs="+", choices=sorted(SOURCES), default=["github"],
                        help="Sources to search (default: github)")
    parser.add_argument("--providers", nargs="+", default=["openai"],
                        choices=providers.PROVIDER_IDS + ["all"],
                        help="Providers to search for (default: openai)")
    parser.add_argument("--shard-types", nargs="+",
                        choices=["language", "extension", "combo", "filename", "path", "basic"],
                        help="Only these shard types (default: all a source has)")
    parser.add_argument("--max-shards", type=int, help="Maximum number of shards to search")
    parser.add_argument("--per-page", type=int, default=100, dest="per_page",
                        help="GitHub results per page (default: 100, max: 100)")
    parser.add_argument("--max-pages-per-shard", type=int, default=10,
                        help="GitHub pages per shard (default: 10)")
    parser.add_argument("--count", type=int, default=500,
                        help="Results requested per shard on Sourcegraph (default: 500)")
    parser.add_argument("--delay", type=float, default=2.0,
                        help="Delay between shards in seconds (default: 2.0)")
    parser.add_argument("--output", help="Output directory, or a path ending in .json")
    parser.add_argument("--list-shards", action="store_true", help="List the shards and exit")
    return parser


def build_shards(args) -> list:
    """A flat list of (source, shard), cut to max_shards."""
    wanted = [SOURCES[name] for name in dict.fromkeys(args.source)]
    selected = providers.select_providers(args.providers)
    pairs = [(source, shard) for source in wanted for shard in source.shards(selected, args.shard_types)]
    return pairs[:args.max_shards] if args.max_shards else pairs


def add_hit(findings: dict, source, hit):
    for found in providers.scan(hit.text):
        key = found["key"]
        record = findings.setdefault(key, {"key": key, "provider": found["provider"], "occurrences": []})
        if record["provider"] == providers.UNCLASSIFIED and found["provider"] != providers.UNCLASSIFIED:
            record["provider"] = found["provider"]
        occurrence = {"source": source.name, "repo": hit.repo, "path": hit.path, "context": found["context"],
                       "committed_at": getattr(hit, "committed_at", None)}
        if len(record["occurrences"]) < MAX_OCCURRENCES:
            record["occurrences"].append(occurrence)


def run_shards(pairs, args) -> dict:
    findings = {}
    stats = {"shards": {}, "failed": {}}
    # Credentials are resolved once per source, so a missing login costs one call.
    common = {"per_page": args.per_page, "max_pages": args.max_pages_per_shard, "count": args.count}
    prepared = {}
    for source in dict.fromkeys(source for source, _ in pairs):
        try:
            prepared[source.name] = {**common, **source.prepare()}
        except SourceUnavailable as error:
            console.print(f"[red]{source.name}: {error}[/red]")
            pairs = [pair for pair in pairs if pair[0] is not source]
    if not pairs:
        return {"findings": findings, "stats": stats}
    with Progress(TextColumn("[progress.description]{task.description}"), BarColumn(),
                  console=console) as progress:
        task = progress.add_task("Processing shards...", total=len(pairs))
        for index, (source, shard) in enumerate(pairs, 1):
            progress.update(task, description=f"Shard {index}/{len(pairs)}: {shard.description}")
            stats["shards"].setdefault(source.name, 0)
            stats["shards"][source.name] += 1
            try:
                for hit in source.run(shard, **prepared[source.name]):
                    add_hit(findings, source, hit)
            except KeyboardInterrupt:
                console.print("[red]Interrupted by user[/red]")
                break
            except SourceUnavailable as error:  # the login went away mid-run
                console.print(f"[red]{source.name}: {error}[/red]")
                rest = [pair for pair in pairs[index:] if pair[0] is source]
                stats["shards"][source.name] -= len(rest)
                stats["failed"][source.name] = stats["failed"].get(source.name, 0) + len(rest)
                pairs = [pair for pair in pairs if pair[0] is not source]
            except Exception as error:  # a failed shard should not stop the others
                stats["failed"][source.name] = stats["failed"].get(source.name, 0) + 1
                console.print(f"[red]Shard failed: {type(error).__name__}: {str(error)[:120]}[/red]")
            progress.advance(task, 1)
            if index < len(pairs) and args.delay > 0:
                time.sleep(args.delay)
    return {"findings": findings, "stats": stats}


def output_paths(output: str) -> dict:
    """Honor the old --output meaning: a directory, or a file path ending in .json."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    stem = f"keys_{stamp}"
    if not output:
        base = stem
    elif output.endswith(".json"):
        base = output[:-len(".json")]
    elif os.path.isdir(output) or output.endswith(("/", os.sep)):
        base = os.path.join(output, stem)
    else:
        base = output
    return {"json": f"{base}.json", "keys": f"{base}_keys.txt",
            "classified": f"{base}_classified.txt", "stats": f"{base}_stats.txt"}


def save_results(findings: dict, stats: dict, output: str = None) -> dict:
    paths = output_paths(output)
    for path in paths.values():
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    ordered = sorted(findings.values(), key=lambda f: (f["provider"], f["key"]))
    with open(paths["json"], "w") as f:
        json.dump(ordered, f, indent=2)
    with open(paths["keys"], "w") as f:
        for record in ordered:
            f.write(record["key"] + "\n")
    with open(paths["classified"], "w") as f:
        for record in ordered:
            f.write(f"{record['provider']}\t{record['key']}\n")
    per_provider = {}
    for record in ordered:
        per_provider[record["provider"]] = per_provider.get(record["provider"], 0) + 1
    per_source = {}
    for name in sorted({occurrence["source"] for record in ordered for occurrence in record["occurrences"]}):
        per_source[name] = sum(1 for r in ordered if any(o["source"] == name for o in r["occurrences"]))
    with open(paths["stats"], "w") as f:
        f.write("UNIQUE KEYS BY PROVIDER\n" + "=" * 50 + "\n")
        for name, count in sorted(per_provider.items(), key=lambda item: -item[1]):
            f.write(f"{name}: {count}\n")
        f.write("\nUNIQUE KEYS BY SOURCE\n" + "=" * 50 + "\n")
        for name, count in per_source.items():
            f.write(f"{name}: {count}\n")
        f.write("\nSHARDS\n" + "=" * 50 + "\n")
        for name, count in stats["shards"].items():
            f.write(f"{name}: {count} run, {stats['failed'].get(name, 0)} failed\n")
    return paths


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    selected = providers.select_providers(args.providers)
    pairs = build_shards(args)
    if args.list_shards:
        from rich.table import Table
        table = Table(title=f"{len(pairs)} shards")
        for column in ("Source", "Provider", "Type", "Description", "Query"):
            table.add_column(column, overflow="fold")
        for source, shard in pairs:
            table.add_row(source.name, shard.provider, shard.type, shard.description, shard.query)
        console.print(table)
        return 0

    print_section("AI PROVIDER KEY SEARCH")
    unavailable = {name: SOURCES[name].available() for name in dict.fromkeys(args.source)
                   if SOURCES[name].available()}
    print_info_panel("Search parameters", {
        "Sources": ", ".join(dict.fromkeys(args.source)),
        "Providers": ", ".join(p.label for p in selected),
        "Shards": str(len(pairs)),
        "Shard types": ", ".join(args.shard_types) if args.shard_types else "All types",
        "Max pages per shard": str(args.max_pages_per_shard),
        "Delay between shards": f"{args.delay}s",
    })
    if unavailable:
        print_info_panel("Unavailable sources", unavailable)
    pairs = [(source, shard) for source, shard in pairs if not source.available()]
    if not pairs:
        console.print("[red]No usable source. Log in or set the needed token, then retry.[/red]")
        return 1

    result = run_shards(pairs, args)
    findings, stats = result["findings"], result["stats"]
    paths = save_results(findings, stats, args.output) if findings else None

    summary = {
        "Unique keys": str(len(findings)),
        "Shards run": str(sum(stats["shards"].values())),
        "Shards failed": str(sum(stats["failed"].values())),
    }
    if findings:
        summary["Results file"] = paths["json"]
        summary["Keys file"] = paths["keys"]
        summary["Classified file"] = paths["classified"]
    print_info_panel("Search complete", summary)
    if not findings:
        console.print("[yellow]No keys found across the selected shards[/yellow]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
