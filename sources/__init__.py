"""Search sources. Each one turns provider patterns into queries and yields text."""

from dataclasses import dataclass, field
from typing import Iterator


@dataclass
class Shard:
    """One query against one source."""
    source: str
    provider: str
    query: str
    description: str
    type: str = "basic"          # basic, language, extension, combo, filename, path
    extra: dict = field(default_factory=dict)


@dataclass
class Hit:
    """Text that may hold a key, with where it came from."""
    repo: str
    path: str
    text: str
    committed_at: str = None   # when the commit was made, when the source knows


class SourceUnavailable(Exception):
    """The source cannot be used on this machine (missing login, token, ...)."""


class SourceError(Exception):
    """A query failed and gave up."""


class Source:
    """Interface every source implements."""

    name = ""
    # Shard types this source can narrow a query with.
    types = ("basic", "language")

    def available(self) -> str:
        """Return an empty string when usable, else the reason it is not."""
        return ""

    def shards(self, providers, types=None) -> list:
        """Build the shards for the given providers, optionally limited to types."""
        raise NotImplementedError

    def run(self, shard: Shard, **options) -> Iterator[Hit]:
        """Yield every hit for one shard."""
        raise NotImplementedError

    def prepare(self) -> dict:
        """Resolve credentials once. Raises SourceUnavailable when it cannot."""
        return {}


def keep_types(shards, types):
    return [s for s in shards if s.type in types] if types else shards


def seeds_of(providers):
    """Literal prefixes for sources that search with plain strings."""
    for provider in providers:
        for seed in provider.seeds:
            yield provider, seed
