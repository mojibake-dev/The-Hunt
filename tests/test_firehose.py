"""Offline tests for the firehose push-stream collector.

No network: the GitHub API is replaced by a fake session serving canned
responses, and the GH Archive dump is a small gzip built in memory.
"""

import gzip
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests

import firehose  # noqa: E402
from tests.test_providers import KEYS  # noqa: E402


class FakeResponse:
    def __init__(self, status, data=None, headers=None, content=b""):
        self.status_code = status
        self.headers = headers or {}
        self._data = data
        self.content = content

    def json(self):
        if self._data is None:
            raise ValueError("no body")
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"http {self.status_code}")


class FakeSession:
    """get(url, headers) through a (url, headers) -> FakeResponse callable."""

    def __init__(self, serve):
        self.serve = serve
        self.calls = []

    def get(self, url, headers=None, timeout=None):
        self.calls.append((url, headers))
        return self.serve(url, headers or {})


def events_page(events):
    return [json.dumps(event).encode() for event in events]


def make_push(event_id, repo, shas):
    return {"id": str(event_id), "type": "PushEvent",
            "payload": {"repository": {"name": repo},
                        "commits": [{"sha": sha} for sha in shas]}}


def make_commit(key, removed_key=None):
    added = "+API_KEY = \"" + key + "\"\n+X = 1\n"
    removed = ""
    if removed_key:
        removed = "-OLD = \"" + removed_key + "\"\n"
    patch = "@@ -1,2 +1,2 @@\n" + removed + added
    return {"files": [{"filename": ".env", "patch": patch}]}


def archive_bytes(events):
    return gzip.compress(b"\n".join(json.dumps(e).encode() for e in events))


class PatchTests(unittest.TestCase):
    def test_added_lines_only(self):
        patch = "@@ -1 +1 @@\n-old = \"" + KEYS["openai"] + "\"\n+new = \"" + KEYS["groq"] + "\"\n+++ done"
        text = firehose.added_lines(patch)
        self.assertIn(KEYS["groq"], text)
        self.assertNotIn(KEYS["openai"], text)

    def test_push_of(self):
        push = firehose.push_of(make_push(1, "owner/repo", ["abc"]))
        self.assertEqual(push, ("owner/repo", ["abc"]))
        self.assertIsNone(firehose.push_of({"id": "2", "type": "WatchEvent"}))
        self.assertIsNone(firehose.push_of(make_push(3, "", ["abc"])))
        self.assertIsNone(firehose.push_of(make_push(4, "owner/repo", [])))
        # the lean live shape: repo at the top level, only the head sha
        lean = {"id": "5", "type": "PushEvent", "repo": {"name": "owner/lean"},
                "payload": {"head": "def"}}
        self.assertEqual(firehose.push_of(lean), ("owner/lean", ["def"]))

    def test_parse_hour_and_last_complete(self):
        self.assertEqual(firehose.parse_hour("2026-12-25-05"), "2026-12-25-05")
        self.assertEqual(firehose.parse_hour("2026122505"), "2026-12-25-05")
        with self.assertRaises(SystemExit):
            firehose.parse_hour("nonsense")
        hour = firehose.last_complete_hour(datetime(2026, 12, 25, 6, 30, tzinfo=timezone.utc))
        self.assertEqual(hour, "2026-12-25-05")

    def test_seen_dedups_and_forgets(self):
        seen = firehose.Seen(capacity=2)
        self.assertFalse(seen.already("a"))
        self.assertTrue(seen.already("a"))
        seen.already("b")
        seen.already("c")   # evicts "a"
        self.assertFalse(seen.already("a"))


class ScanCommitTests(unittest.TestCase):
    def test_scan_commit_reads_added_lines_only(self):
        commit = make_commit(KEYS["openai"], removed_key=KEYS["groq"])
        session = FakeSession(lambda url, headers: FakeResponse(200, commit))
        findings = {}
        self.assertTrue(firehose.scan_commit(findings, firehose.EVENTS, session,
                                              "owner/repo", "abc", firehose.Budget(10), {}))
        self.assertEqual(list(findings), [KEYS["openai"]])
        self.assertEqual(findings[KEYS["openai"]]["occurrences"][0]["source"], "events")

    def test_budget_blocks_the_fetch(self):
        session = FakeSession(lambda url, headers: FakeResponse(200, make_commit(KEYS["openai"])))
        findings = {}
        self.assertFalse(firehose.scan_commit(findings, firehose.EVENTS, session,
                                              "owner/repo", "abc", firehose.Budget(0), {}))
        self.assertEqual(session.calls, [])
        self.assertEqual(findings, {})

    def test_budget_resets_each_period(self):
        budget = firehose.Budget(1, period=100)
        budget.spend()
        self.assertFalse(budget.allow())
        budget.reset_at = 0   # period over
        self.assertTrue(budget.allow())


class LiveTests(unittest.TestCase):
    def _live(self, serve, tmp, **kwargs):
        session = FakeSession(serve)
        output = os.path.join(tmp, "runs")
        os.makedirs(output, exist_ok=True)
        return firehose.Live(session, {"Authorization": "Bearer x"}, output,
                             os.path.join(tmp, "state.json"),
                             kwargs.get("flush_size", 200), kwargs.get("flush_interval", 900))

    def test_poll_dedup_and_skip_pushes(self):
        page = [make_push(100, "owner/repo", ["sha1"]), {"id": "101", "type": "WatchEvent"}]
        commit = make_commit(KEYS["openai"])
        state = {"etag": None}

        def serve(url, headers):
            if url == firehose.EVENTS_URL:
                if state["etag"] and headers.get("If-None-Match") == state["etag"]:
                    return FakeResponse(304)
                response = FakeResponse(200, page, {"X-Poll-Interval": "20", "ETag": state["etag"] or 'W/"x"'})
                state["etag"] = 'W/"x"'
                return response
            return FakeResponse(200, commit)

        with tempfile.TemporaryDirectory() as tmp:
            live = self._live(serve, tmp)
            result = live.poll_once()
            self.assertEqual(result["pushes"], 1)
            self.assertEqual(result["scanned"], 1)
            self.assertEqual(result["keys"], 1)
            self.assertEqual(live.poll_interval, 20)
            # nothing new since the ETag answered 304
            self.assertEqual(live.poll_once(), "not-modified")
            # the same page re-served (etag expired) dedups by event id
            state["etag"] = None
            self.assertEqual(live.poll_once(), {"events": 2, "pushes": 0, "scanned": 0,
                                               "keys": 1, "budget": 1})

    def test_state_skips_old_event_ids(self):
        page = [make_push(5, "owner/repo", ["sha1"])]
        with tempfile.TemporaryDirectory() as tmp:
            live = self._live(lambda url, headers: FakeResponse(200, page), tmp)
            live.last_event_id = 10
            result = live.poll_once()
            self.assertEqual(result["pushes"], 0)

    def test_flush_writes_a_batch(self):
        page = [make_push(7, "owner/repo", ["sha1"])]
        commit = make_commit(KEYS["openai"])
        with tempfile.TemporaryDirectory() as tmp:
            live = self._live(lambda url, headers: FakeResponse(200, page if url == firehose.EVENTS_URL else commit),
                              tmp, flush_size=1)
            live.poll_once()
            # state persists on every poll, not only on flush, so a
            # restart keeps the last event id even when nothing was found
            state = json.load(open(os.path.join(tmp, "state.json")))
            self.assertEqual(state["last_event_id"], 7)
            self.assertTrue(live.flush_if_due())
            paths = [f for f in os.listdir(live.output)]
            self.assertTrue(any(f.startswith("keys_") and f.endswith(".json") for f in paths), paths)
            self.assertEqual(live.findings, {})
            # state was persisted with the last event id
            live.poll_once()   # re-poll: event id 7 dedups, no growth
            self.assertEqual(live.findings, {})


class ArchiveTests(unittest.TestCase):
    def test_archive_hour_scans_push_events(self):
        events = [make_push(1, "owner/repo", ["sha1"]),
                  {"id": "2", "type": "WatchEvent"},
                  make_push(3, "owner/other", ["sha2"])]
        dump = archive_bytes(events)
        commit = make_commit(KEYS["groq"])

        def serve(url, headers):
            if "gharchive" in url:
                return FakeResponse(200, None, {}, dump)
            return FakeResponse(200, commit)

        with tempfile.TemporaryDirectory() as tmp:
            output = os.path.join(tmp, "runs")
            os.makedirs(output)
            code = firehose.archive_hour("2026-12-25-05", FakeSession(serve),
                                         {"Authorization": "Bearer x"}, output, max_commits=10, delay=0)
            self.assertEqual(code, 0)
            batches = [f for f in os.listdir(output) if f.endswith(".json")]
            self.assertEqual(len(batches), 1)
            records = json.load(open(os.path.join(output, batches[0])))
            self.assertEqual(records[0]["key"], KEYS["groq"])
            self.assertEqual(records[0]["provider"], "groq")
            sources = {o["source"] for o in records[0]["occurrences"]}
            self.assertEqual(sources, {"gharchive"})

    def test_archive_budget_caps_commits(self):
        events = [make_push(1, "owner/repo", ["sha1", "sha2"])]
        dump = archive_bytes(events)
        session = FakeSession(lambda url, headers: FakeResponse(
            200, None, {}, dump) if "gharchive" in url else FakeResponse(200, make_commit(KEYS["groq"])))
        with tempfile.TemporaryDirectory() as tmp:
            output = os.path.join(tmp, "runs")
            os.makedirs(output)
            code = firehose.archive_hour("2026-12-25-05", session, {}, output, max_commits=1, delay=0)
            self.assertEqual(code, 0)
            commit_calls = [url for url, _ in session.calls if "commits" in url]
            self.assertEqual(len(commit_calls), 1)

    def test_archive_download_failure_exits(self):
        session = FakeSession(lambda url, headers: FakeResponse(404))
        with tempfile.TemporaryDirectory() as tmp:
            code = firehose.archive_hour("2026-12-25-05", session, {}, os.path.join(tmp, "runs"), 10, 0)
            self.assertEqual(code, 2)


class MainTests(unittest.TestCase):
    def test_refuses_output_that_is_not_a_runs_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "notadir")
            self.assertEqual(firehose.main(["--mode", "archive", "--output", path]), 2)


if __name__ == "__main__":
    unittest.main()
