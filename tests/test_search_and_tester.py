"""Offline tests for the search sources, the search CLI and the tester."""

import json
import glob
import os
import re
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import providers  # noqa: E402
import search  # noqa: E402
import tester  # noqa: E402
import allowlist  # noqa: E402
from sources import Hit, SourceError  # noqa: E402
from sources.github import GitHubSource, DIMENSIONS  # noqa: E402
from sources.grepapp import GrepAppSource, parse_results, parse_sse  # noqa: E402
from sources.sourcegraph import SourcegraphSource, matches_in, parse_events, text_of  # noqa: E402
from tests.test_providers import KEYS  # noqa: E402

GREP_TEXT = """Repository: owner/repo
Path: src/config.py
URL: https://github.com/owner/repo/blob/main/src/config.py
License: MIT

Snippets:
--- Snippet 1 (Line 3) ---
key = "gsk_" + "a"

--- Snippet 2 (Line 9) ---
other = 1
"""

STREAM = [
    "event: progress",
    'data: {"done":false,"matchCount":1}',
    "",
    "event: matches",
    'data: [{"repository":"owner/repo","path":".env","chunkMatches":[{"content":"A=gsk_123\\nB=1"}],',
    'data:  "lineMatches":[{"line":"B=1"}],"line":"A=gsk_123"}]',
    "",
    "event: error",
    'data: {"message":"bad query"}',
    "",
]


class GitHubShardTests(unittest.TestCase):
    def test_first_seed_reproduces_the_original_shards(self):
        shards = GitHubSource().shards([providers.get_provider("openai")])
        self.assertEqual(len(DIMENSIONS), 64)
        self.assertEqual(len(shards), 3 * 64)
        self.assertEqual(shards[0].query, "sk-proj- language:python")
        self.assertEqual(shards[63].query, "sk-proj-")
        self.assertEqual(shards[64].query, "sk-svcacct- language:python")
        self.assertEqual(shards[1].type, "language")

    def test_shard_types_filter(self):
        shards = GitHubSource().shards([providers.get_provider("groq")], ["basic"])
        self.assertEqual([s.query for s in shards], ["gsk_"])

    def test_token_prefers_environment_over_gh_cli(self):
        from unittest import mock
        from sources.github import get_github_token, SourceUnavailable
        saved = os.environ.pop("GITHUB_TOKEN", None)
        try:
            os.environ["GITHUB_TOKEN"] = "env-token"
            self.assertEqual(get_github_token(), "env-token")
            del os.environ["GITHUB_TOKEN"]
            # with no env token, the gh CLI is consulted; if it has no
            # login either, the source refuses to run
            with mock.patch("sources.github.subprocess.run") as run:
                run.return_value.stdout = ""
                run.return_value.returncode = 0
                with self.assertRaises(SourceUnavailable):
                    get_github_token()
        finally:
            if saved is not None:
                os.environ["GITHUB_TOKEN"] = saved
            else:
                os.environ.pop("GITHUB_TOKEN", None)


class SourcegraphTests(unittest.TestCase):
    def test_parse_events_joins_the_data_lines_of_one_event(self):
        events = list(parse_events(STREAM))
        self.assertEqual([e for e, _ in events], ["progress", "matches", "error"])
        self.assertIn('"lineMatches"', events[1][1])

    def test_matches_and_errors(self):
        matches = list(matches_in(STREAM[:7]))
        self.assertEqual(len(matches), 1)
        hit = text_of(matches[0])
        self.assertIn("A=gsk_123", hit)
        self.assertIn("B=1", hit)
        with self.assertRaises(SourceError):
            list(matches_in(STREAM))

    def test_every_query_includes_forks_and_archives(self):
        shards = SourcegraphSource().shards(providers.select_providers(["all"]))
        self.assertTrue(all("fork:yes archived:yes" in s.query for s in shards))
        self.assertEqual(shards[0].type, "basic")
        self.assertTrue(shards[1].query.endswith("lang:python"))


class GrepAppTests(unittest.TestCase):
    def test_parse_results(self):
        hits = parse_results(GREP_TEXT)
        self.assertEqual([(h.repo, h.path) for h in hits], [("owner/repo", "src/config.py")] * 2)
        self.assertIn("gsk_", hits[0].text)
        self.assertNotIn("Repository:", hits[0].text)

    def test_parse_sse_joins_an_events_data_lines(self):
        # an event's data may arrive split across data: lines; the SSE
        # join is a newline, so a pretty-printed payload reassembles
        # exactly as one frame
        pretty = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"n": 1}}, indent=2)
        stream = ("event: message\n"
                  + "\n".join(f"data: {line}" for line in pretty.splitlines()) + "\n\n")
        events = parse_sse(stream)
        self.assertEqual(events, [pretty])
        self.assertEqual([json.loads(e) for e in events],
                         [{"jsonrpc": "2.0", "id": 1, "result": {"n": 1}}])

    def test_parse_sse_multiple_events_and_trailing_without_blank(self):
        one = json.dumps({"id": 1})
        two = json.dumps({"id": 2})
        stream = f"event: message\ndata: {one}\n\nblah\ndata: {two}\n"
        self.assertEqual([json.loads(e) for e in parse_sse(stream)], [{"id": 1}, {"id": 2}])

    def test_rpc_raises_loudly_on_unparsable_frames(self):
        from unittest import mock
        from sources import SourceError
        from sources import grepapp

        class Truncated:
            status_code = 200
            text = 'data: {"jsonrpc": "2.0", "result": {"content": [{"text": "abc'

        class Session:
            def post(self, *a, **k):
                return Truncated()

        with mock.patch.object(grepapp.time, "sleep"):
            with self.assertRaises(SourceError) as ctx:
                grepapp.rpc(Session(), "tools/call", {"name": "x"})
        self.assertIn("unparsable frames", str(ctx.exception))

    def test_rpc_parses_split_frames(self):
        from sources import grepapp
        pretty = json.dumps({"result": {"content": [{"type": "text", "text": GREP_TEXT}]}}, indent=2)

        class Split:
            status_code = 200
            text = ("event: message\n"
                    + "\n".join(f"data: {line}" for line in pretty.splitlines()) + "\n\n")

        class Session:
            def post(self, *a, **k):
                return Split()

        messages = grepapp.rpc(Session(), "tools/call", {"name": "searchGitHub"})
        self.assertEqual(len(messages), 1)
        self.assertIn("Repository: owner/repo", messages[0]["result"]["content"][0]["text"])

    def test_rpc_fails_loudly_on_newline_corrupted_frames(self):
        # a frame split mid-string is corrupt; it must never parse into
        # wrong data, and it must never pass as a silent zero-result
        from unittest import mock
        from sources import SourceError
        from sources import grepapp
        message = json.dumps({"result": {"content": [{"type": "text", "text": GREP_TEXT}]}})

        class Corrupt:
            status_code = 200
            text = ("event: message\n"
                    f"data: {message[:20]}\ndata: {message[20:40]}\ndata: {message[40:]}\n\n")

        class Session:
            def post(self, *a, **k):
                return Corrupt()

        with mock.patch.object(grepapp.time, "sleep"):
            with self.assertRaises(SourceError) as ctx:
                grepapp.rpc(Session(), "tools/call", {"name": "searchGitHub"})
        self.assertIn("unparsable frames", str(ctx.exception))


class SearchTests(unittest.TestCase):
    def test_add_hit_dedupes_and_upgrades_the_provider(self):
        findings = {}
        search.add_hit(findings, GrepAppSource(), Hit("a/b", ".env", "DEEPSEEK_KEY=" + KEYS["deepseek"] + " x"))
        search.add_hit(findings, GrepAppSource(), Hit("c/d", "config.py", "KEY=" + KEYS["deepseek"]))
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[KEYS["deepseek"]]["provider"], "deepseek")

    def test_output_paths_keeps_the_old_meaning_of_output(self):
        self.assertTrue(search.output_paths(None)["keys"].startswith("keys_"))
        self.assertTrue(search.output_paths("out/")["keys"].startswith(os.path.join("out", "keys_")))
        self.assertEqual(search.output_paths("run.json")["keys"], "run_keys.txt")

    def test_save_results(self):
        findings, stats = {}, {"shards": {"grepapp": 1}, "failed": {}}
        search.add_hit(findings, GrepAppSource(), Hit("a/b", ".env", "X=" + KEYS["groq"]))
        with tempfile.TemporaryDirectory() as tmp:
            paths = search.save_results(findings, stats, tmp)
            with open(paths["keys"]) as f:
                self.assertEqual(f.read(), KEYS["groq"] + "\n")
            with open(paths["classified"]) as f:
                self.assertEqual(f.read(), "groq\t" + KEYS["groq"] + "\n")
            with open(paths["json"]) as f:
                self.assertEqual(json.load(f)[0]["occurrences"][0]["repo"], "a/b")
            with open(paths["stats"]) as f:
                self.assertIn("groq: 1", f.read())

    def test_build_shards_slices_and_orders_by_source(self):
        args = search.build_parser().parse_args(["--source", "github", "sourcegraph", "--max-shards", "2"])
        pairs = search.build_shards(args)
        self.assertEqual([source.name for source, _ in pairs], ["github", "github"])


class TesterTests(unittest.TestCase):
    def test_unknown_shape_key_skips_without_crashing(self):
        # regression: this path once raised NameError (UNCLASSIFIED/INVALID
        # not imported); it must record a skip, not die
        result = tester.check_api_key("not-a-key-shape-at-all")
        self.assertEqual(result.provider, providers.UNCLASSIFIED)
        self.assertEqual(result.outcome, providers.INVALID)
        self.assertIn("SKIPPED", result.reason)

    def test_parallel_probe_exception_is_recorded_not_raised(self):
        # regression: the wrapper path referenced UNCLASSIFIED/INCONCLUSIVE
        # unimported; a crashing item must yield a result, not a NameError
        def boom(item):
            raise ValueError("boom")
        original = tester.test_key_wrapper
        tester.test_key_wrapper = boom
        try:
            results = tester.run_parallel([("whatever", 0, None, None)], max_workers=1)
        finally:
            tester.test_key_wrapper = original
        self.assertEqual(results[0][0], "whatever")
        self.assertEqual(results[0][1].outcome, providers.INCONCLUSIVE)
        self.assertIn("EXCEPTION", results[0][1].reason)

    def test_read_and_slice(self):
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
            f.write("key1\n\n key2 \nkey3\n")
            name = f.name
        try:
            keys = tester.read_keys(name)
        finally:
            os.unlink(name)
        self.assertEqual(keys, ["key1", "key2", "key3"])
        self.assertEqual(tester.slice_keys(keys, 1, 1), ["key2"])

    def test_group_by_outcome(self):
        results = [("a", providers.ProbeResult("openai", "LIVE", "x")),
                   ("b", providers.ProbeResult("groq", "RESTRICTED", "y"))]
        self.assertEqual(tester.group_by_outcome(results),
                         {"valid_keys": ["a"], "valid_keys_restricted": ["b"]})

class DatasetTests(unittest.TestCase):
    def _record(self, key, repo, provider="groq"):
        return {"key": key, "provider": provider,
                "occurrences": [{"source": "github", "repo": repo, "path": ".env", "context": ""}]}

    def test_ingest_is_idempotent_and_export_is_clean(self):
        import dataset
        with tempfile.TemporaryDirectory() as tmp:
            run = os.path.join(tmp, "keys_1.json")
            with open(run, "w") as f:
                json.dump([self._record(KEYS["groq"], "owner/repo"),
                           self._record(KEYS["openai"], "owner/other", "openai")], f)
            db = os.path.join(tmp, "ds.db")
            dataset.main(["--db", db, run])
            dataset.main(["--db", db, run])   # ingesting the same run twice must not duplicate
            conn = sqlite3.connect(db)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM occurrences").fetchone()[0], 2)
            export = os.path.join(tmp, "agg.db")
            dataset.main(["--db", db, run, "--export", export])
            agg = sqlite3.connect(export)
            tables = sorted(r[0] for r in agg.execute("SELECT name FROM sqlite_master WHERE type='table'"))
            self.assertEqual(tables, sorted(dataset.VIEW_NAMES))
            for t in tables:
                cols = [c[1] for c in agg.execute(f"PRAGMA table_info({t})")]
                # key material never ships; key_id is an opaque integer reference
                self.assertFalse([c for c in cols if "key" in c
                                  and not (c.endswith("keys") or c == "key_id")], (t, cols))
            blob = "\n".join(str(r) for t in tables for r in agg.execute(f"SELECT * FROM {t}"))
            self.assertEqual(providers.scan(blob), [])
            self.assertEqual(agg.execute("SELECT keys FROM keysearch_v_totals").fetchone()[0], 2)
            self.assertEqual(agg.execute("SELECT valid_keys FROM keysearch_v_totals").fetchone()[0], 0)
            # validity data enters only from an authorized tester run's detailed file
            detailed = os.path.join(tmp, "probe_results_detailed_x.txt")
            with open(detailed, "w") as f:
                f.write(f"Key: {KEYS['groq']}\nProvider: groq\nOutcome: LIVE\nReason: stub\n" + "-" * 80 + "\n"
                        f"Key: {KEYS['openai']}\nProvider: openai\nOutcome: INVALID\nReason: stub\n" + "-" * 80 + "\n")
            dataset.main(["--db", db, run, "--results", detailed, "--export", export])
            self.assertEqual(sqlite3.connect(export).execute("SELECT valid_keys FROM keysearch_v_totals").fetchone()[0], 1)

    def test_migrations_exist_are_idempotent_and_grant_only_views(self):
        import dataset
        migrations = sorted(glob.glob("db/migrations/*.sql"))
        self.assertGreaterEqual(len(migrations), 2)
        first, union = open(migrations[0]).read(), "".join(open(m).read() for m in migrations)
        self.assertIn("keysearch_schema_migrations", first)
        for table in ("keysearch_keys", "keysearch_occurrences", "keysearch_repos",
                      "keysearch_key_validity", "keysearch_disclosures"):
            self.assertIn(f"CREATE TABLE IF NOT EXISTS {table}", union)
        for view in dataset.VIEW_NAMES:
            self.assertIn(f"CREATE OR REPLACE VIEW {view}", union)
        self.assertNotIn("DROP ", union.upper())
        self.assertIn("ALTER TABLE keysearch_occurrences ADD COLUMN IF NOT EXISTS exposure_class", union)
        self.assertIn("GROUP BY o.repo, r.stars, r.forks", union)
        # the read boundary: grafana_ro is granted every view and only views
        granted = set()
        for match in re.finditer(r"GRANT SELECT ON ([^;]+) TO grafana_ro", union):
            granted |= set(re.findall(r"keysearch_v_\w+", match.group(1)))
        self.assertEqual(granted, set(dataset.VIEW_NAMES))
        for view in dataset.VIEW_NAMES:
            self.assertLess(union.index(f"CREATE OR REPLACE VIEW {view}"), union.rindex("GRANT SELECT"))
        self.assertNotRegex(union, r"GRANT[^;]+keysearch_keys\b")

    def test_every_grouped_view_groups_every_selected_column(self):
        # Postgres rejects a selected column that the GROUP BY omits; the
        # same bug shipped twice (0001, then 0002) without a real database
        # to apply the migrations. This is the static form of that check.
        union = "".join(open(m).read() for m in sorted(glob.glob("db/migrations/*.sql")))
        for view in re.finditer(r"CREATE OR REPLACE VIEW (\w+) AS\s+(.*?);", union, re.S):
            name, body = view.group(1), view.group(2)
            if "GROUP BY" not in body:
                continue
            select_list, group = body.split("GROUP BY", 1)
            select_list = select_list.split("FROM", 1)[0]
            stripped = re.sub(r"\w+\([^()]*\)", "", select_list)       # aggregate calls
            stripped = re.sub(r"CASE.*?END", "", stripped, flags=re.S)  # aliased expressions
            for column in re.findall(r"\b(\w+\.\w+)\b", stripped):
                self.assertIn(column, group, f"{name}: {column} is selected but not grouped")

    def test_placeholders_never_enter_the_dataset_and_can_be_pruned(self):
        import dataset
        with tempfile.TemporaryDirectory() as tmp:
            run = os.path.join(tmp, "keys_1.json")
            with open(run, "w") as f:
                json.dump([self._record(KEYS["groq"], "owner/repo"),
                           self._record("AIzaSy" + "0" * 33, "owner/other", "google")], f)
            db = os.path.join(tmp, "ds.db")
            dataset.main(["--db", db, run])
            conn = dataset.connect(db)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM keys").fetchone()[0], 1)
            conn.execute("INSERT INTO keys (key, platform, first_seen, last_seen) VALUES (?, ?, 'x', 'x')",
                         ("sk-proj-" + "y" * 40, "unclassified"))
            conn.commit()
            conn.close()
            empty = os.path.join(tmp, "empty")
            os.makedirs(empty)
            dataset.main(["--db", db, empty, "--prune-placeholders"])
            conn = dataset.connect(db)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM keys").fetchone()[0], 1)

    def test_validity_counts_the_latest_outcome_per_key(self):
        # a key that stops working stops being valid: latest row wins
        import dataset
        with tempfile.TemporaryDirectory() as tmp:
            run = os.path.join(tmp, "keys_run.json")
            with open(run, "w") as f:
                json.dump([self._record(KEYS["groq"], "me/mine")], f)
            db = os.path.join(tmp, "ds.db")
            dataset.main(["--db", db, run])
            conn = dataset.connect(db)
            key_id = conn.execute("SELECT key_id FROM keys").fetchone()[0]
            for outcome, checked_at in (("LIVE", "2026-12-01T00:00:00+00:00"),
                                        ("LIVE", "2026-12-08T00:00:00+00:00"),
                                        ("INVALID", "2026-12-15T00:00:00+00:00")):
                conn.execute("INSERT INTO key_validity VALUES (?, ?, ?)", (key_id, outcome, checked_at))
            conn.commit()
            conn.close()
            export = os.path.join(tmp, "agg.db")
            dataset.main(["--db", db, run, "--export", export])
            agg = sqlite3.connect(export)
            self.assertEqual(agg.execute("SELECT valid_keys FROM keysearch_v_totals").fetchone()[0], 0)
            self.assertEqual(agg.execute("SELECT outcome, checked_at FROM keysearch_v_validity").fetchone(),
                             ("INVALID", "2026-12-15T00:00:00+00:00"))

    def test_leak_test_skips_without_a_checkout(self):
        # the deployed node has no git and no checkout; the test must
        # skip there, not error the converge
        from tests import test_no_estate_leaks as leaks
        with tempfile.TemporaryDirectory() as tmp:
            original_root = leaks.ROOT
            leaks.ROOT = tmp   # a directory with no .git
            try:
                case = leaks.NoPrivateInfrastructureTest("test_tracked_files_name_no_private_addresses")
                case.setUp()
                with self.assertRaises(unittest.SkipTest):
                    case.test_tracked_files_name_no_private_addresses()
            finally:
                leaks.ROOT = original_root

    def test_push_fails_closed_without_libpq_vars(self):
        import dataset
        with tempfile.TemporaryDirectory() as tmp:
            run = os.path.join(tmp, "keys_1.json")
            with open(run, "w") as f:
                json.dump([self._record(KEYS["groq"], "owner/repo")], f)
            db = os.path.join(tmp, "ds.db")
            dataset.main(["--db", db, run])
            saved = {k: os.environ.pop(k, None) for k in
                     ("PGHOST", "PGPORT", "PGDATABASE", "PGUSER", "PGPASSWORD")}
            try:
                # exits 2, nothing pushed, without libpq variables
                self.assertEqual(dataset.main(["--db", db, run, "--push"]), 2)
            finally:
                for k, v in saved.items():
                    if v is not None:
                        os.environ[k] = v

    def test_parse_models(self):
        self.assertEqual(tester.parse_models(["groq=m1", "xai=m2"]), {"groq": "m1", "xai": "m2"})
        with self.assertRaises(SystemExit):
            tester.parse_models(["groq"])

    def test_main_parallel_wiring(self):
        # Regression: main must pass --workers through to run_parallel.
        import tempfile

        import providers
        real_probe = tester.providers.probe
        tester.providers.probe = (
            lambda key, provider, model=None, session=None, **_:
            providers.ProbeResult(provider.id, providers.LIVE, f"stub {key[:6]}"))
        try:
            with tempfile.TemporaryDirectory() as tmp:
                allow_file = os.path.join(tmp, "allow.txt")
                with open(allow_file, "w") as f:
                    f.write("direct:\n")
                key_file = os.path.join(tmp, "keys.txt")
                with open(key_file, "w") as f:
                    f.write(KEYS["groq"] + "\n" + KEYS["openai"] + "\n")
                output = os.path.join(tmp, "out")
                code = tester.main(["--file", key_file, "--allowlist", allow_file,
                                    "--workers", "3", "--output", output])
                self.assertEqual(code, 0)
                detailed = [name for name in os.listdir(output) if name.startswith("probe_results_detailed")]
                self.assertEqual(len(detailed), 1)
        finally:
            tester.providers.probe = real_probe

    def _probe_stub(self):
        import providers
        return (lambda key, provider, model=None, session=None, **_:
                providers.ProbeResult(provider.id, providers.LIVE, "stub"))

    def test_no_allowlist_means_no_testing(self):
        real_probe = tester.providers.probe
        tester.providers.probe = self._probe_stub()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                key_file = os.path.join(tmp, "keys.txt")
                with open(key_file, "w") as f:
                    f.write(KEYS["groq"] + "\n")
                self.assertEqual(tester.main(["--file", key_file]), 2)
        finally:
            tester.providers.probe = real_probe

    def test_allow_list_wildcard(self):
        # the wildcard admits every repository, for internal deployments
        with tempfile.TemporaryDirectory() as tmp:
            wild = os.path.join(tmp, "wild.txt")
            with open(wild, "w") as f:
                f.write("repo:owner/mine\nrepo:*\n")
            allow = allowlist.AllowList.load(wild)
            self.assertTrue(allow.allows_repo("anyone/anything"))
            self.assertTrue(allow.allows_repo(""))
            self.assertEqual(allow.describe()["Repositories"], "ALL (wildcard)")
            # a wildcard does NOT open direct-key mode
            self.assertFalse(allow.direct)
            with open(wild, "w") as f:
                f.write("org:*\n")
            allow = allowlist.AllowList.load(wild)
            self.assertTrue(allow.allows_repo("x/y"))
            self.assertTrue(allow.allows_repo("z"))
            with open(wild, "w") as f:
                f.write("*\n")
            allow = allowlist.AllowList.load(wild)
            self.assertTrue(allow.allows_repo("anything/at/all"))
            # and without a wildcard line, nothing extra is admitted
            tight = os.path.join(tmp, "tight.txt")
            with open(tight, "w") as f:
                f.write("repo:owner/mine\n")
            allow = allowlist.AllowList.load(tight)
            self.assertFalse(allow.allows_repo("owner/other"))
            self.assertEqual(allow.describe()["Repositories"], "1")

    def test_allow_list_gates_direct_mode_and_repos(self):
        real_probe = tester.providers.probe
        tester.providers.probe = self._probe_stub()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                allow_file = os.path.join(tmp, "allow.txt")
                with open(allow_file, "w") as f:
                    f.write("# my scope\nrepo:owner/mine\norg:MyOrg\n")
                allow = allowlist.AllowList.load(allow_file)
                self.assertTrue(allow.allows_repo("owner/mine"))
                self.assertTrue(allow.allows_repo("github.com/MyOrg/anything"))
                self.assertFalse(allow.allows_repo("owner/other"))
                self.assertFalse(allow.direct)

                # direct mode is off without a 'direct:' line
                key_file = os.path.join(tmp, "keys.txt")
                with open(key_file, "w") as f:
                    f.write(KEYS["groq"] + "\n")
                self.assertEqual(tester.main(["--file", key_file, "--allowlist", allow_file]), 2)

                # dataset mode tests only keys from allow-listed repos
                dataset = os.path.join(tmp, "results.json")
                with open(dataset, "w") as f:
                    json.dump([{"key": KEYS["groq"], "provider": "groq",
                                "occurrences": [{"source": "github", "repo": "owner/mine", "path": ".env", "context": ""}]},
                               {"key": KEYS["openai"], "provider": "openai",
                                "occurrences": [{"source": "github", "repo": "owner/other", "path": ".env", "context": ""}]}], f)
                output = os.path.join(tmp, "out")
                self.assertEqual(tester.main(["--dataset", dataset, "--allowlist", allow_file,
                                              "--output", output, "--sequential"]), 0)
                detailed = [n for n in os.listdir(output) if n.startswith("probe_results_detailed")][0]
                content = open(os.path.join(output, detailed)).read()
                self.assertIn(KEYS["groq"], content)
                self.assertNotIn(KEYS["openai"], content)
        finally:
            tester.providers.probe = real_probe

    def test_direct_line_enables_direct_mode(self):
        real_probe = tester.providers.probe
        tester.providers.probe = self._probe_stub()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                allow_file = os.path.join(tmp, "allow.txt")
                with open(allow_file, "w") as f:
                    f.write("direct:\n")
                key_file = os.path.join(tmp, "keys.txt")
                with open(key_file, "w") as f:
                    f.write(KEYS["groq"] + "\n")
                output = os.path.join(tmp, "out")
                self.assertEqual(tester.main(["--file", key_file, "--allowlist", allow_file,
                                              "--output", output]), 0)
        finally:
            tester.providers.probe = real_probe


class WatchTests(unittest.TestCase):
    """The persistent tester: new batches tested as they land, weekly sweep."""

    def _stub(self):
        calls = []

        def probe(key, provider, model=None, session=None):
            calls.append(key)
            return providers.ProbeResult(provider.id if provider else providers.UNCLASSIFIED,
                                         providers.LIVE, "stub completion")
        return probe, calls

    def _batch(self, tmp, name, key, repo):
        path = os.path.join(tmp, "runs", name)
        with open(path, "w") as f:
            json.dump([{"key": key, "provider": "groq",
                        "occurrences": [{"source": "github", "repo": repo, "path": ".env", "context": ""}]}], f)
        return path

    def test_watch_tests_each_new_batch_once(self):
        import dataset
        real_probe = tester.providers.probe
        probe, calls = self._stub()
        tester.providers.probe = probe
        try:
            with tempfile.TemporaryDirectory() as tmp:
                runs = os.path.join(tmp, "runs")
                os.makedirs(runs)
                allow = os.path.join(tmp, "allow.txt")
                with open(allow, "w") as f:
                    f.write("repo:me/mine\n")
                mine = self._batch(tmp, "keys_mine.json", KEYS["groq"], "me/mine")
                self._batch(tmp, "keys_other.json", KEYS["openai"], "other/yours")
                out = os.path.join(tmp, "out")
                db = os.path.join(tmp, "ds.db")
                dataset.ingest_run(dataset.connect(db), mine)   # so results can fold back in
                watch = tester.Watch(runs, allowlist.AllowList.load(allow), out, db=db,
                                     state_path=os.path.join(tmp, "state.json"))
                batches, tested = watch.cycle()
                self.assertEqual((batches, tested), (2, 1))   # only the allow-listed key
                self.assertEqual(calls, [KEYS["groq"]])
                # results folded into the dataset: the key is LIVE
                conn = sqlite3.connect(db)
                self.assertEqual(conn.execute(
                    "SELECT outcome FROM key_validity").fetchone()[0], "LIVE")
                conn.close()
                # the same batches are not tested twice
                self.assertEqual(watch.cycle(), (0, 0))
                # a re-landed batch (new mtime) is tested again
                os.utime(mine, (1, 2))
                self.assertEqual(watch.cycle(), (1, 1))
        finally:
            tester.providers.probe = real_probe

    def test_watch_runs_on_nothing_with_an_empty_allow_list(self):
        real_probe = tester.providers.probe
        probe, calls = self._stub()
        tester.providers.probe = probe
        try:
            with tempfile.TemporaryDirectory() as tmp:
                runs = os.path.join(tmp, "runs")
                os.makedirs(runs)
                allow = os.path.join(tmp, "allow.txt")
                open(allow, "w").close()
                self._batch(tmp, "keys_a.json", KEYS["groq"], "someone/elses")
                watch = tester.Watch(runs, allowlist.AllowList.load(allow),
                                     os.path.join(tmp, "out"), db=os.path.join(tmp, "ds.db"),
                                     state_path=os.path.join(tmp, "state.json"))
                # an empty cycle is a normal cycle: no probes, no error
                self.assertEqual(watch.cycle(), (1, 0))
                self.assertEqual(watch.cycle(), (0, 0))
                self.assertEqual(calls, [])
                # and the weekly sweep on nothing is a normal sweep too
                self.assertEqual(watch.sweep(), 0)
                self.assertGreater(watch.last_sweep, 0)
        finally:
            tester.providers.probe = real_probe

    def test_weekly_sweep_retests_the_dataset(self):
        import dataset
        real_probe = tester.providers.probe
        probe, calls = self._stub()
        tester.providers.probe = probe
        try:
            with tempfile.TemporaryDirectory() as tmp:
                db = os.path.join(tmp, "ds.db")
                conn = dataset.connect(db)
                os.makedirs(os.path.join(tmp, "runs"), exist_ok=True)
                mine = self._batch(tmp, "keys_run.json", KEYS["groq"], "me/mine")
                other = self._batch(tmp, "keys_other.json", KEYS["openai"], "other/yours")
                dataset.ingest_run(conn, mine)
                dataset.ingest_run(conn, other)
                conn.close()
                allow = os.path.join(tmp, "allow.txt")
                with open(allow, "w") as f:
                    f.write("repo:me/mine\n")
                watch = tester.Watch(os.path.join(tmp, "runs"), allowlist.AllowList.load(allow),
                                     os.path.join(tmp, "out"), db=db,
                                     state_path=os.path.join(tmp, "state.json"))
                self.assertEqual(len(tester.keys_from_database(db, watch.allow)), 1)
                self.assertEqual(watch.sweep(), 1)
                self.assertEqual(calls, [KEYS["groq"]])   # only the key with allow-listed provenance
                # a key appearing in both a denied and an allowed repo still counts
                conn = dataset.connect(db)
                conn.execute("UPDATE occurrences SET repo = 'me/mine' WHERE repo = 'other/yours'")
                conn.commit()
                conn.close()
                self.assertEqual(len(tester.keys_from_database(db, watch.allow)), 2)
        finally:
            tester.providers.probe = real_probe

    def test_watch_main_without_allow_list_stays_default_deny(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs = os.path.join(tmp, "runs")
            os.makedirs(runs)
            self.assertEqual(tester.main(["--watch", runs]), 2)


if __name__ == "__main__":
    unittest.main()
