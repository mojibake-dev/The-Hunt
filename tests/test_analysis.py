"""Exposure classes, fork collapse, commit times, whole-push scanning,
prioritized archive spending, and the disclosure workflow. Offline."""

import json
import os
from datetime import datetime, timedelta, timezone
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import dataset  # noqa: E402
import exposure  # noqa: E402
import firehose  # noqa: E402
import disclose  # noqa: E402
from tests.test_providers import KEYS  # noqa: E402


def record(key, repo, path, committed_at=None, provider="google"):
    occurrence = {"source": "sourcegraph", "repo": repo, "path": path, "context": ""}
    if committed_at:
        occurrence["committed_at"] = committed_at
    return {"key": key, "provider": provider, "occurrences": [occurrence]}


class ExposureClassTests(unittest.TestCase):
    def test_rules_and_their_precedence(self):
        self.assertEqual(exposure.exposure_class("app/firebase_options.dart"), "firebase-client")
        self.assertEqual(exposure.exposure_class("tests/firebase_options.dart"), "firebase-client")
        self.assertEqual(exposure.exposure_class("desktop/e2e/login.spec.mjs"), "test-harness")
        self.assertEqual(exposure.exposure_class(".env.example"), "template")
        self.assertEqual(exposure.exposure_class(".env"), "likely-live")
        self.assertEqual(exposure.exposure_class("deploy/prod/secrets.yaml"), "likely-live")
        self.assertEqual(exposure.exposure_class("lib/main.py"), "other")


class DatasetAnalysisTests(unittest.TestCase):
    def _build(self, tmp):
        run = os.path.join(tmp, "keys_1.json")
        with open(run, "w") as f:
            ten_days_ago = (datetime.now(timezone.utc) - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
            json.dump([record(KEYS["google"], "me/origin", "app/.env", ten_days_ago),
                       record(KEYS["google"], "copier/fork", "app/.env", ten_days_ago),
                       record(KEYS["groq"], "me/origin", "tests/x.spec.ts", provider="groq"),
                       record(KEYS["openai"], "me/origin", "README.md", provider="openai")], f)
        db = os.path.join(tmp, "ds.db")
        dataset.main(["--db", db, run])
        conn = dataset.connect(db)
        conn.executemany("INSERT OR REPLACE INTO repos VALUES (?, ?, ?, NULL, NULL, ?, ?, ?)",
                         [("me/origin", 500, 3, "x", 0, None),
                          ("copier/fork", 2, 0, "x", 1, "me/origin")])
        conn.commit()
        return db, conn

    def test_ingest_assigns_exposure_and_commit_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            db, conn = self._build(tmp)
            rows = dict(conn.execute("SELECT path, exposure_class FROM occurrences"))
            self.assertEqual(rows["app/.env"], "likely-live")
            self.assertEqual(rows["tests/x.spec.ts"], "test-harness")
            self.assertEqual(rows["README.md"], "template")
            self.assertEqual(conn.execute("SELECT committed_at FROM occurrences WHERE path='README.md'").fetchone()[0], None)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM occurrences WHERE committed_at IS NOT NULL").fetchone()[0], 2)

    def test_exposure_view_counts_by_class_and_platform(self):
        with tempfile.TemporaryDirectory() as tmp:
            db, conn = self._build(tmp)
            view = {(c, p): n for c, p, n in conn.execute("SELECT exposure_class, platform, keys FROM v_exposure")}
            self.assertEqual(view[("likely-live", "google")], 1)   # forks count once per key
            self.assertEqual(view[("test-harness", "groq")], 1)

    def test_forks_collapse_onto_their_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            db, conn = self._build(tmp)
            top = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT repo, keys, stars FROM v_top_repos")}
            self.assertEqual(set(top), {"me/origin"})            # the fork is not a repository of its own
            self.assertEqual(top["me/origin"], (3, 500))         # stars from the root

    def test_exposure_age_buckets(self):
        with tempfile.TemporaryDirectory() as tmp:
            db, conn = self._build(tmp)
            age = dict(conn.execute("SELECT exposed_for, keys FROM v_exposure_age"))
            self.assertEqual(age.get("<30 days"), 1)   # relative to now, so the test cannot age
            self.assertEqual(age.get("unknown"), 2)   # the two keys with no commit time

    def test_old_dataset_is_upgraded_and_backfilled(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "old.db")
            conn = sqlite3.connect(db)
            conn.executescript(dataset.SCHEMA)   # the old shape: none of the new columns exist yet
            conn.execute("INSERT INTO keys (key, platform, first_seen, last_seen) VALUES ('k', 'google', 'x', 'x')")
            conn.execute("INSERT INTO occurrences (key_id, source, repo, path, run, found_at) "
                         "VALUES (1, 's', 'a/b', '.env', 'r', 'x')")
            conn.commit()
            conn.close()
            conn = dataset.connect(db)   # upgrade runs on connect
            cols = [r[1] for r in conn.execute("PRAGMA table_info(occurrences)")]
            self.assertIn("exposure_class", cols)
            self.assertEqual(conn.execute("SELECT exposure_class FROM occurrences").fetchone()[0], "likely-live")


class FirehoseAnalysisTests(unittest.TestCase):
    class Resp:
        def __init__(self, status, data):
            self.status_code, self._data, self.headers = status, data, {}

        def json(self):
            return self._data

    def test_scan_commit_carries_the_commit_time(self):
        patch = "@@ -1 +1 @@\n+K=" + KEYS["groq"] + "\n"
        commit = {"commit": {"author": {"date": "2026-06-01T12:00:00Z"}},
                  "files": [{"filename": ".env", "patch": patch}]}
        class Session:
            def get(self, url, headers=None, timeout=None):
                return FirehoseAnalysisTests.Resp(200, commit)

        session = Session()
        findings = {}
        firehose.scan_commit(findings, firehose.EVENTS, session, "a/b", "abc", firehose.Budget(5), {})
        self.assertEqual(findings[KEYS["groq"]]["occurrences"][0]["committed_at"], "2026-06-01T12:00:00Z")

    def test_rest_of_push_lists_the_earlier_commits(self):
        class Session:
            def get(self, url, **k):
                return FirehoseAnalysisTests.Resp(200, {"commits": [{"sha": "s1"}, {"sha": "s2"}]})

        budget = firehose.Budget(5)
        shas = firehose.rest_of_push(Session(), "a/b", "b" * 40, "h" * 40, budget, {})
        self.assertEqual(shas, ["s1", "s2"])
        self.assertEqual(budget.spent, 1)
        self.assertEqual(firehose.rest_of_push(Session(), "a/b", firehose.NO_COMMIT, "h", budget, {}), [])

    def test_push_priority_prefers_hinted_messages(self):
        hinted = {"payload": {"commits": [{"message": "add firebase config"}], "repository": {"stargazers_count": 500}}}
        plain = {"payload": {"commits": [{"message": "readme"}]}}
        self.assertGreater(firehose.push_priority(hinted), firehose.push_priority(plain))


class DisclosureTests(unittest.TestCase):
    def test_prepare_writes_advisories_and_mark_records_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = os.path.join(tmp, "keys_1.json")
            with open(run, "w") as f:
                json.dump([record(KEYS["google"], "me/mine", "app/.env")], f)
            db = os.path.join(tmp, "ds.db")
            dataset.main(["--db", db, run])
            out = os.path.join(tmp, "adv")
            written = disclose.prepare(dataset.connect(db), out, "likely-live")
            self.assertEqual([w[0] for w in written], ["me/mine"])
            text = open(written[0][1]).read()
            self.assertIn("me/mine", text)
            self.assertNotIn(KEYS["google"], text)      # masked, never the key
            key_id = dataset.connect(db).execute("SELECT key_id FROM keys").fetchone()[0]
            self.assertEqual(disclose.main(["--db", db, "--mark", str(key_id), "me/mine", "notified", "--note", "sent by hand"]), 0)
            rows = dataset.connect(db).execute("SELECT state, notified_at, note FROM v_disclosure").fetchall()
            self.assertEqual(rows[0][0], "notified")
            self.assertEqual(rows[0][2], "sent by hand")


if __name__ == "__main__":
    unittest.main()
