#!/usr/bin/env python3
"""Disclosure workflow: prepare advisories for exposed keys, track the outcome.

The dataset knows which keys sit where and how they are exposed. This turns
that into something a maintainer can act on, and records what became of it.
It prepares and records; it never sends. Sending an advisory to a person is
a decision and an act, and both stay with whoever makes them.

    disclose.py --open                         likely-live keys by repository
    disclose.py --prepare --output advisories/ write one advisory per repository
    disclose.py --mark KEY_ID owner/repo notified|fixed [--note "..."]
"""

import argparse
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import requests  # noqa: E402

import dataset  # noqa: E402
from ui import console, mask  # noqa: E402

STATES = ("open", "notified", "fixed", "invalid")

TEMPLATE = """# Security advisory: exposed credentials in {repo}

{count} credential(s) matching {platforms} key formats are present in this
public repository. They were found by an automated scan of public code and are
reported so they can be rotated. No attempt was made to use them.

{table}

Please rotate any of these that are real, and consider moving secrets to
environment variables or a secret manager. Keys in {likely} are the ones most
likely to be live; Firebase client keys ({firebase}) are embedded by design
and are only as safe as the application's access rules.

Contact on record for the repository: {contact}

This report was prepared from public information only.
"""


def candidates(conn, exposure="likely-live"):
    """Keys of one exposure class, grouped by repository."""
    rows = conn.execute(
        "SELECT o.repo, k.key_id, k.key, k.platform, o.path, MIN(o.committed_at) "
        "FROM occurrences o JOIN keys k ON k.key_id = o.key_id "
        "WHERE o.exposure_class = ? AND o.repo != '' "
        "GROUP BY o.repo, k.key_id ORDER BY o.repo, k.key_id", (exposure,)).fetchall()
    by_repo = {}
    for repo, key_id, key, platform, path, committed in rows:
        by_repo.setdefault(repo, []).append((key_id, key, platform, path, committed))
    return by_repo


def maintainer_contact(token, repo):
    """An address or a profile, from the repository's latest commit or owner."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    owner = repo.split("/", 1)[0]
    try:
        response = requests.get(f"https://api.github.com/repos/{repo}/commits",
                                headers=headers, params={"per_page": 1}, timeout=30)
        if response.status_code == 200:
            commits = response.json()
            if commits:
                author = (commits[0].get("commit") or {}).get("author") or {}
                email = author.get("email") or ""
                if email and "noreply" not in email:
                    return email
    except requests.RequestException:
        pass
    return f"https://github.com/{owner}"


def prepare(conn, output, exposure, token=None):
    """One advisory file per repository."""
    os.makedirs(output, exist_ok=True)
    written = []
    for repo, keys in candidates(conn, exposure).items():
        stem = repo.replace("/", "__")
        path = os.path.join(output, f"advisory_{stem}.md")
        lines = []
        for _, key, platform, file_path, committed in keys:
            when = f", in the code since {committed[:10]}" if committed else ""
            lines.append(f"- `{mask(key)}` ({platform}) in `{file_path}`{when}")
        platforms = ", ".join(sorted({k[2] for k in keys}))
        with open(path, "w") as f:
            f.write(TEMPLATE.format(repo=repo, count=len(keys), platforms=platforms,
                                    table="\n".join(lines), likely=exposure,
                                    firebase="firebase_options.dart and similar",
                                    contact=maintainer_contact(token, repo)))
        written.append((repo, path))
    return written


def mark(conn, key_id, repo, state, note=None):
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO disclosures (key_id, repo, state, notified_at, fixed_at, note) "
        "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (key_id, repo) DO UPDATE SET "
        "state = EXCLUDED.state, notified_at = COALESCE(EXCLUDED.notified_at, notified_at), "
        "fixed_at = COALESCE(EXCLUDED.fixed_at, fixed_at), note = COALESCE(EXCLUDED.note, note)",
        (int(key_id), repo.lower(), state,
         now if state == "notified" else None,
         now if state in ("fixed", "invalid") else None, note))
    conn.commit()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Prepare and track disclosures of exposed keys")
    parser.add_argument("--db", default="dataset.db")
    parser.add_argument("--class", dest="exposure", default="likely-live", choices=("likely-live", "test-harness"))
    parser.add_argument("--open", action="store_true", help="list candidate keys by repository")
    parser.add_argument("--prepare", action="store_true", help="write advisory files")
    parser.add_argument("--output", default="advisories/")
    parser.add_argument("--mark", nargs=3, metavar=("KEY_ID", "REPO", "STATE"))
    parser.add_argument("--note")
    parser.add_argument("--list", action="store_true", help="show disclosure records")
    args = parser.parse_args(argv)

    conn = dataset.connect(args.db)
    if args.mark:
        key_id, repo, state = args.mark
        if state not in STATES:
            console.print(f"[red]state must be one of {STATES}[/red]")
            return 2
        mark(conn, key_id, repo, state, args.note)
        console.print(f"[green]key {key_id} in {repo}: {state}[/green]")
        return 0
    if args.list:
        for row in conn.execute("SELECT * FROM v_disclosure"):
            console.print("  " + " | ".join(str(c) for c in row))
        return 0
    if args.open or not args.prepare:
        for repo, keys in candidates(conn, args.exposure).items():
            console.print(f"[cyan]{repo}[/cyan]  {len(keys)} key(s)")
        return 0
    if args.prepare:
        try:
            from sources.github import get_github_token
            token = get_github_token()
        except Exception:
            token = None
        written = prepare(conn, args.output, args.exposure, token)
        console.print(f"[green]{len(written)} advisories written to {args.output}[/green]")
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
