#!/usr/bin/env python3
"""Deprecated entry point.

The GitHub search now lives in search.py, which takes the same shard options
and adds other providers and sources:

    python3 search.py --shard-types language extension --max-shards 20
    python3 search.py --source github sourcegraph --providers all

Results are named keys_<ts>_* instead of github_keys_sharded_*.
"""

from search import main

if __name__ == "__main__":
    raise SystemExit(main())
