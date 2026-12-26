"""Probe tests against a local HTTP server. No request leaves the machine."""

import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import providers  # noqa: E402
from tests.test_providers import KEYS  # noqa: E402

CHAT_OK = '{"choices":[{"message":{"content":"pong"}}]}'
ANTHROPIC_OK = '{"content":[{"type":"text","text":"pong"}]}'
GOOGLE_OK = '{"candidates":[{"content":{"parts":[{"text":"pong"}]}}]}'


class Handler(BaseHTTPRequestHandler):
    """Answers every request with whatever the test last set on the server."""

    def log_message(self, *args):
        pass

    def _answer(self):
        server = self.server
        status, body = server.answers[min(len(server.requests), len(server.answers) - 1)]
        server.requests.append({"method": self.command, "path": self.path,
                                "body": json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}"),
                                "headers": {k.lower(): v for k, v in self.headers.items()}})
        payload = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST = _answer


class ProbeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}/v1/chat/completions"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        self.server.requests = []
        self.server.answers = [(200, CHAT_OK)]
        self.sleep = providers.time.sleep
        providers.time.sleep = lambda seconds: None

    def tearDown(self):
        providers.time.sleep = self.sleep

    def test_live_key_sends_a_small_generation_request(self):
        result = providers.probe(KEYS["openai"], providers.probe_fixture(providers.get_provider("openai"), self.url))
        self.assertEqual(result.outcome, "LIVE")
        request = self.server.requests[0]
        self.assertEqual(request["method"], "POST")
        self.assertEqual(request["body"]["model"], "gpt-4o-mini")
        self.assertLessEqual(request["body"]["max_tokens"], providers.MAX_TOKENS)
        self.assertEqual(request["headers"]["authorization"], "Bearer " + KEYS["openai"])

    def test_anthropic_uses_its_own_headers_and_body(self):
        provider = providers.probe_fixture(providers.get_provider("anthropic"), self.url)
        self.server.answers = [(200, ANTHROPIC_OK)]
        providers.probe(KEYS["anthropic"], provider)
        request = self.server.requests[0]
        self.assertEqual(request["headers"]["x-api-key"], KEYS["anthropic"])
        self.assertEqual(request["headers"]["anthropic-version"], "2023-06-01")
        self.assertIn("max_tokens", request["body"])
        self.assertNotIn("authorization", request["headers"])

    def test_google_puts_the_key_in_the_query_string(self):
        url = self.url.replace("/v1/chat/completions", "/v1beta/models/{model}:generateContent?key={key}")
        self.server.answers = [(200, GOOGLE_OK)]
        result = providers.probe(KEYS["google"], providers.probe_fixture(providers.get_provider("google"), url))
        self.assertEqual(result.outcome, "LIVE")
        self.assertIn(":generateContent?key=" + KEYS["google"], self.server.requests[0]["path"])

    def test_whoami_uses_get(self):
        self.server.answers = [(200, '{"name":"someone"}')]
        provider = providers.probe_fixture(providers.get_provider("huggingface"), self.url)
        self.assertEqual(providers.probe(KEYS["huggingface"], provider).outcome, "AUTHENTICATED")
        self.assertEqual(self.server.requests[0]["method"], "GET")

    def test_401_is_asked_once_and_is_invalid(self):
        self.server.answers = [(401, '{"error":{"message":"Incorrect API key provided"}}')]
        result = providers.probe(KEYS["openai"], providers.probe_fixture(providers.get_provider("openai"), self.url))
        self.assertEqual((result.outcome, len(self.server.requests)), ("INVALID", 1))

    def test_model_override(self):
        provider = providers.probe_fixture(providers.get_provider("openai"), self.url)
        providers.probe(KEYS["openai"], provider, model="some-other-model")
        self.assertEqual(self.server.requests[0]["body"]["model"], "some-other-model")

    def test_400_bad_key_is_asked_once(self):
        self.server.answers = [(400, '{"error":{"message":"API key not valid"}}')]
        provider = providers.probe_fixture(providers.get_provider("google"), self.url)
        result = providers.probe(KEYS["google"], provider)
        self.assertEqual((result.outcome, len(self.server.requests)), ("INVALID", 1))

    def test_rejected_model_is_inconclusive(self):
        self.server.answers = [(404, '{"error":{"message":"The model does not exist"}}')]
        result = providers.probe(KEYS["openai"], providers.probe_fixture(providers.get_provider("openai"), self.url))
        self.assertEqual((result.outcome, len(self.server.requests)), ("INCONCLUSIVE", 1))
        self.assertIn("MODEL_UNAVAILABLE", result.reason)

    def test_server_error_is_retried_then_reported(self):
        self.server.answers = [(500, '{"error":"boom"}'), (503, "{}"), (200, CHAT_OK)]
        result = providers.probe(KEYS["openai"], providers.probe_fixture(providers.get_provider("openai"), self.url))
        self.assertEqual((result.outcome, len(self.server.requests)), ("LIVE", 3))

    def test_closed_port_is_inconclusive_not_invalid(self):
        provider = providers.probe_fixture(providers.get_provider("openai"), "http://127.0.0.1:9/x")
        result = providers.probe(KEYS["openai"], provider, attempts=1, timeout=2)
        self.assertEqual(result.outcome, "INCONCLUSIVE")


if __name__ == "__main__":
    unittest.main()
