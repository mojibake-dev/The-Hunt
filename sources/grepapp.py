"""grep.app, through its MCP endpoint.

The JSON endpoint under grep.app/api answers scripts with a bot challenge and
that challenge is not bypassed here. The MCP endpoint at mcp.grep.app is the
route grep.app's owner publishes for programs: a stateless JSON-RPC call that
returns one page of results per query, with no paging that this module could
find.
"""

import json
import time

import requests

from sources import Hit, Shard, Source, SourceError, keep_types
from ui import console

MCP = "https://mcp.grep.app"
LANGUAGES = ["Python", "JavaScript", "TypeScript", "Go", "Java", "PHP", "Ruby", "Shell"]


def parse_sse(text: str) -> list:
    """Complete SSE payloads, one per event: the event's data lines joined.

    An event's data may arrive split across several data: lines (the SSE
    spec says to join them with newlines; some servers split a single
    JSON payload that way), so a data: line on its own is not a frame."""
    events, data = [], []
    for line in text.splitlines():
        if line.startswith("data:"):
            rest = line[len("data:"):]
            data.append(rest[1:] if rest.startswith(" ") else rest)   # exactly one space
        elif not line.strip():
            if data:
                events.append("\n".join(data))
            data = []
    if data:
        events.append("\n".join(data))
    return events


def parse_message(payload: str) -> dict:
    """One SSE payload to a JSON-RPC message.

    The join is the newline the SSE spec says, so a pretty-printed
    payload reassembles exactly. A newline that lands inside a string
    literal makes a corrupt frame; parsing must fail loudly on those,
    never accept them into wrong data."""
    return json.loads(payload)


def rpc(session, method: str, params: dict = None) -> list:
    """Call the MCP endpoint. Returns the parsed message objects."""
    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    last_error = None
    for attempt in range(3):
        try:
            response = session.post(MCP, json=body, timeout=90, headers={
                "Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
        except requests.RequestException as error:
            raise SourceError(f"{type(error).__name__} while calling grep.app") from None
        if response.status_code != 200:
            if response.status_code in (429, 502, 503, 504) and attempt < 2:
                time.sleep(15 * (attempt + 1))
                continue
            raise SourceError(f"grep.app answered HTTP {response.status_code}")
        try:
            return [parse_message(event) for event in parse_sse(response.text)]
        except ValueError as error:   # a split or truncated frame: never a silent zero
            last_error = error
            time.sleep(1 * (attempt + 1))
    raise SourceError(f"grep.app sent unparsable frames: {str(last_error)[:120]}")


def parse_results(text: str) -> list:
    """Turn the tool's text into hits: Repository, Path, then numbered snippets."""
    hits, repo, path, snippet = [], None, None, []

    def flush():
        if repo and path and any(line.strip() for line in snippet):
            hits.append(Hit(repo, path, "\n".join(snippet)))

    for line in text.split("\n"):
        if line.startswith("Repository: "):
            flush()
            repo, path, snippet = line[len("Repository: "):].strip(), None, []
        elif line.startswith("Path: "):
            path = line[len("Path: "):].strip()
        elif line.startswith("--- Snippet"):
            flush()
            snippet = []
        elif line.startswith(("URL: ", "License: ", "Snippets:")):
            continue
        elif repo:
            snippet.append(line)
    flush()
    return hits


class GrepAppSource(Source):
    name = "grepapp"

    def available(self) -> str:
        return ""

    def shards(self, providers, types=None) -> list:
        out = []
        for provider in providers:
            out.append(Shard(self.name, provider.id, provider.search_regex,
                             f"{provider.label}: all repositories", "basic"))
            for lang in LANGUAGES:
                out.append(Shard(self.name, provider.id, provider.search_regex,
                                 f"{provider.label}: {lang}", "language", {"language": lang}))
        return keep_types(out, types)

    def run(self, shard: Shard, session=None, **_):
        session = session or requests.Session()
        arguments = {"query": shard.query, "useRegexp": True}
        if shard.extra.get("language"):
            arguments["language"] = [shard.extra["language"]]
        total = 0
        for message in rpc(session, "tools/call", {"name": "searchGitHub", "arguments": arguments}):
            if message.get("error"):
                raise SourceError(f"grep.app error: {str(message['error'])[:200]}")
            result = message.get("result") or {}
            for content in result.get("content", []):
                for hit in parse_results(content.get("text", "")):
                    total += 1
                    yield hit
        console.print(f"[cyan]grep.app returned {total} snippets[/cyan]")
