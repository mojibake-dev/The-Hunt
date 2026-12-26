"""GitHub code search through the REST API.

GitHub returns at most 1,000 results per query, so the search is split into
shards (language, extension, combination, filename, path and basic) for each
literal provider prefix. Code search allows 10 requests a minute.
"""

import os
import shutil
import subprocess
import time

import requests
from rich.progress import BarColumn, Progress, TextColumn, TimeRemainingColumn

from sources import Hit, Shard, Source, SourceUnavailable, keep_types
from ui import console, print_info_panel

API = "https://api.github.com/search/code"

# (type, query suffix, label). Order is kept: a run with one seed starts with the
# same shards the original single-provider tool used.
LANGUAGES = ["python", "javascript", "typescript", "java", "php", "ruby", "go",
             "rust", "csharp", "cpp", "c", "shell", "powershell", "yaml", "json"]
EXTENSIONS = ["env", "config", "ini", "conf", "properties", "settings", "cfg",
              "toml", "yml", "yaml", "json", "txt", "log", "py", "js", "ts"]
COMBOS = [
    ("python", "py"), ("python", "config"), ("python", "ini"),
    ("javascript", "js"), ("javascript", "json"), ("javascript", "config"),
    ("typescript", "ts"), ("typescript", "json"),
    ("shell", "env"), ("shell", "config"), ("shell", "ini"),
    ("powershell", "config"), ("powershell", "ini"),
    ("java", "properties"), ("java", "config"),
    ("php", "config"), ("ruby", "config"), ("go", "config"),
]
FILENAMES = ["env", "config", "settings", "local", "dev", "prod", "development", "production"]
PATHS = ["config", "env", "settings", ".github", "docker", "scripts"]

DIMENSIONS = (
    [("language", f"language:{lang}", f"Language: {lang}") for lang in LANGUAGES]
    + [("extension", f"extension:{ext}", f"Extension: .{ext}") for ext in EXTENSIONS]
    + [("combo", f"language:{lang} extension:{ext}", f"Combo: {lang} + .{ext}") for lang, ext in COMBOS]
    + [("filename", f"filename:{name}", f"Filename contains: {name}") for name in FILENAMES]
    + [("path", f"path:{path}", f"Path contains: {path}") for path in PATHS]
    + [("basic", "", "No filter")]
)


def get_github_token() -> str:
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        try:
            result = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, check=True)
            token = result.stdout.strip()
        except (subprocess.CalledProcessError, OSError):
            raise SourceUnavailable("could not get a GitHub token: set GITHUB_TOKEN or run 'gh auth login'")
    if not token:
        raise SourceUnavailable("could not get a GitHub token: set GITHUB_TOKEN or run 'gh auth login'")
    return token


class GitHubSource(Source):
    name = "github"
    types = ("language", "extension", "combo", "filename", "path", "basic")

    def available(self) -> str:
        if not shutil.which("gh"):
            return "the GitHub CLI (gh) is not installed"
        return ""

    def shards(self, providers, types=None) -> list:
        out = []
        for provider in providers:
            for seed in provider.seeds:
                for type_, suffix, label in DIMENSIONS:
                    query = f"{seed} {suffix}".rstrip()
                    out.append(Shard(self.name, provider.id, query,
                                     f"{provider.label} [{seed}] {label}", type_))
        return keep_types(out, types)

    def prepare(self) -> dict:
        return {"token": get_github_token()}

    def run(self, shard: Shard, token: str, per_page: int = 100,
            max_pages: int = 10, **_):
        print_info_panel("Searching shard", {"Source": self.name, "Shard": shard.description,
                                             "Query": shard.query})
        headers = {"Authorization": f"Bearer {token}",
                   "Accept": "application/vnd.github.text-match+json"}
        page, retries = 1, 0
        while page <= max_pages:
            try:
                response = requests.get(API, headers=headers,
                                        params={"q": shard.query, "per_page": per_page, "page": page})
            except requests.RequestException as error:
                console.print(f"[red]ERROR: {type(error).__name__} on page {page}; shard stopped[/red]")
                return
            if response.status_code in (403, 429):
                if retries >= 3:
                    console.print(f"[red]ERROR: rate limit hit 3 times on page {page}; shard stopped[/red]")
                    return
                retries += 1
                wait = _seconds_until_reset(response.headers.get("x-ratelimit-reset"))
                _wait(f"Rate limit hit (retry {retries}/3), waiting...", wait)
                continue
            retries = 0
            if response.status_code != 200:
                console.print(f"[red]ERROR: HTTP {response.status_code} on page {page}; shard stopped[/red]")
                return
            data = response.json()
            items = data.get("items", [])
            if page == 1:
                console.print(f"[blue]Total matches reported: {data.get('total_count', 0)}[/blue]")
            console.print(f"[green]Page {page}: {len(items)} results[/green]")
            if not items:
                return
            found = 0
            for item in items:
                for match in item.get("text_matches", []):
                    found += 1
                    yield Hit(item["repository"]["full_name"], item["path"], match.get("fragment", ""))
            console.print(f"[cyan]{found} matched fragments on page {page}[/cyan]")
            if len(items) < per_page:
                return
            page += 1


def _seconds_until_reset(reset) -> int:
    """Seconds until the limit resets, but never wait more than a minute for it."""
    try:
        seconds = int(float(reset) - time.time()) + 2
    except (TypeError, ValueError):
        seconds = 60
    return max(1, min(seconds, 60))


def _wait(description: str, seconds: int):
    with Progress(TextColumn("[progress.description]{task.description}"), BarColumn(),
                  TimeRemainingColumn(), console=console) as progress:
        task = progress.add_task(description, total=seconds)
        for _ in range(seconds):
            time.sleep(1)
            progress.advance(task, 1)
