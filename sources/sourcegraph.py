"""Sourcegraph public code search, through its stream API.

Every query asks for forks and archived repositories too, because Sourcegraph
excludes both by default. Results come as server-sent events.
"""

import json
import os
import time

import requests

from sources import Hit, Shard, Source, SourceError, keep_types
from ui import console

STREAM = "https://sourcegraph.com/.api/search/stream"
LANGUAGES = ["python", "javascript", "typescript", "go", "java", "php", "ruby", "shell"]


def parse_events(lines):
    """Yield (event, data) pairs from the stream's lines."""
    event, data = None, []
    for line in lines:
        if line.startswith("event:"):
            event = line[len("event:"):].strip()
        elif line.startswith("data:"):
            data.append(line[len("data:"):].strip())
        elif not line.strip():
            if event is not None:
                yield event, "".join(data)
            event, data = None, []
    if event is not None:
        yield event, "".join(data)


def matches_in(lines):
    """Yield match objects from a stream, raising on an error event."""
    for event, data in parse_events(lines):
        if event == "matches" and data:
            yield from json.loads(data)
        elif event == "error":
            raise SourceError(f"sourcegraph reported an error: {data[:200]}")


def _describe(status: int, body: str) -> str:
    """Name a 403 that is really a bot challenge, so nobody mistakes it for a query error."""
    if status == 403 and "Just a moment" in body:
        return ("HTTP 403: sourcegraph served a bot challenge (too many anonymous requests). "
                "Wait before retrying or set SRC_ACCESS_TOKEN")
    return f"sourcegraph answered HTTP {status}"


def text_of(match: dict) -> str:
    """The text of a match: whole chunks plus individual line matches."""
    parts = [chunk.get("content", "") for chunk in match.get("chunkMatches", [])]
    parts += [line.get("line", "") for line in match.get("lineMatches", [])]
    if match.get("line"):
        parts.append(match["line"])
    return "\n".join(dict.fromkeys(part for part in parts if part))


class SourcegraphSource(Source):
    name = "sourcegraph"

    def available(self) -> str:
        return ""

    def shards(self, providers, types=None) -> list:
        out = []
        for provider in providers:
            # type:file is the form that returns results to an anonymous client;
            # type:content returned none in testing.
            base = f"patternType:regexp {provider.search_regex} fork:yes archived:yes type:file"
            out.append(Shard(self.name, provider.id, base,
                             f"{provider.label}: all repositories, forks and archives", "basic"))
            for lang in LANGUAGES:
                out.append(Shard(self.name, provider.id, f"{base} lang:{lang}",
                                 f"{provider.label}: {lang}", "language"))
        return keep_types(out, types)

    def run(self, shard: Shard, count: int = 500, token: str = None, **_):
        token = token or os.environ.get("SRC_ACCESS_TOKEN")
        headers = {"Accept": "text/event-stream"}
        if token:
            headers["Authorization"] = f"token {token}"
        query = f"{shard.query} count:{int(count)}"
        for attempt in range(3):
            try:
                response = requests.get(STREAM, params={"q": query}, headers=headers, stream=True, timeout=120)
            except requests.RequestException as error:
                raise SourceError(f"{type(error).__name__} while querying sourcegraph") from None
            if response.status_code == 200:
                break
            retry_after = response.headers.get("retry-after")
            if response.status_code in (429, 503) and attempt < 2:
                response.close()
                time.sleep(int(retry_after) if retry_after and retry_after.isdigit() else 30 * (attempt + 1))
                continue
            response.close()
            raise SourceError(_describe(response.status_code, response.text))
        total = 0
        with response:
            for match in matches_in(response.iter_lines(decode_unicode=True)):
                total += 1
                yield Hit(match.get("repository", ""), match.get("path", ""), text_of(match))
        console.print(f"[cyan]Sourcegraph returned {total} matches[/cyan]")
