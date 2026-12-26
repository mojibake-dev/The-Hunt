"""Offline tests for the provider registry."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import providers  # noqa: E402

# Fake keys, built to each provider's shape. None of them was ever issued.
import random as _random

# Fabricated keys with realistic entropy: the placeholder filter must pass
# them (they look like keys) while rejecting patterns. Seeded, so the
# suite is deterministic. None of these is a real credential.
_RNG = _random.Random(2026)
_B62 = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"


def _rand(n, alphabet=_B62):
    return "".join(_RNG.choice(alphabet) for _ in range(n))


KEYS = {
    "openai": "sk-proj-" + _rand(48) + "T3BlbkFJ" + _rand(48),
    "anthropic": "sk-ant-api03-" + _rand(93) + "AA",
    "openrouter": "sk-or-v1-" + _rand(64, "0123456789abcdef"),
    "groq": "gsk_" + _rand(52),
    "xai": "xai-" + _rand(80),
    "deepseek": "sk-" + _rand(32, "abcdefghijklmnopqrstuvwxyz0123456789"),
    "google": "AIzaSy" + _rand(33),
    "huggingface": "hf_" + _rand(34),
    "fireworks": "fw_" + _rand(30),
    "cohere": _rand(40),
}
LEGACY_OPENAI = "sk-" + _rand(20) + "T3BlbkFJ" + _rand(20)

NEAR_MISSES = {
    "openrouter": "sk-or-v1-" + "a1" * 31 + "g",   # 63 hex digits and a letter past the alphabet
    "groq": "gsk_" + "a1" * 25 + "a",               # 51 characters
    "anthropic": "sk-ant-api03-" + "x" * 93 + "AB",
    "google": "AIzaSy" + "a" * 32,
}


def provider_of(key, line=None):
    """Scan a line holding the key and report which provider, if any, claimed it."""
    found = [f for f in providers.scan(line or f"API_KEY={key}") if f["key"] == key]
    return found[0]["provider"] if found else None


class RegexTests(unittest.TestCase):
    def test_each_provider_matches_its_own_key(self):
        for name, key in KEYS.items():
            with self.subTest(provider=name):
                line = {"cohere": f"CO_API_KEY={key}", "deepseek": f"DEEPSEEK_API_KEY={key}"}.get(name, f"API_KEY={key}")
                self.assertEqual(provider_of(key, line), name)

    def test_deepseek_needs_its_name_on_the_line(self):
        # Other providers issue keys of the same shape; without the word, it stays unnamed.
        self.assertEqual(provider_of(KEYS["deepseek"]), providers.UNCLASSIFIED)
        self.assertEqual(provider_of(KEYS["deepseek"], f"deepseek_key = {KEYS['deepseek']}"), "deepseek")

    def test_openai_legacy_key_and_project_key(self):
        self.assertEqual(provider_of(LEGACY_OPENAI), "openai")
        self.assertEqual(provider_of("sk-svcacct-" + _rand(40) + "T3BlbkFJ" + _rand(40)), "openai")

    def test_near_misses_are_not_claimed(self):
        for name, key in NEAR_MISSES.items():
            with self.subTest(provider=name):
                self.assertNotEqual(provider_of(key), name)

    def test_classify_names_a_bare_key(self):
        for name, key in KEYS.items():
            if name == "cohere":
                continue
            with self.subTest(provider=name):
                self.assertEqual(providers.classify(key).id, name)
                self.assertEqual(providers.classify(f"Bearer {key}").id, name)
                self.assertEqual(providers.classify(f"'{key}'").id, name)

    def test_cohere_is_not_named_from_shape_alone(self):
        self.assertIsNone(providers.classify(KEYS["cohere"]))

    def test_scan_keeps_a_short_context_without_the_key(self):
        key = KEYS["openrouter"]
        found = providers.scan("OPENROUTER_API_KEY=" + key + " # prod")[0]
        self.assertNotIn(key, found["context"])
        self.assertIn("<key>", found["context"])
        self.assertIn("OPENROUTER_API_KEY=", found["context"])

    def test_classified_key_is_not_also_unclassified(self):
        found = providers.scan(KEYS["openai"])
        self.assertEqual([f["provider"] for f in found], ["openai"])

    def test_select_providers(self):
        self.assertEqual(len(providers.select_providers(["all"])), len(providers.PROVIDERS))
        self.assertEqual(providers.select_providers(["groq"])[0].id, "groq")
        with self.assertRaises(ValueError):
            providers.select_providers(["nope"])


PLACEHOLDERS = {
    "sk-proj-yyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyy": "repeated character run",
    "sk-proj-tu_openai_api_key_aqui": "placeholder phrase",
    "sk-proj-parentpathmarker1234567890": "digit or alphabet sequence",
    "sk-proj-integration-test-api-key": "placeholder phrase",
    "AIzaSy000000000000000000000000000000000": "repeated character run",
}


class PlaceholderTests(unittest.TestCase):
    def test_the_known_placeholders_are_rejected_with_a_reason(self):
        for key, reason in PLACEHOLDERS.items():
            self.assertEqual(providers.placeholder_reason(key), reason, key)
            self.assertIsNone(providers.classify(key), key)      # never a provider's key

    def test_realistic_fixtures_pass_the_filter(self):
        for name, key in KEYS.items():
            self.assertIsNone(providers.placeholder_reason(key), name)

    def test_random_hex_is_not_a_placeholder(self):
        # OpenRouter keys are hex; the entropy floor must not catch them
        import random
        for i in range(20):
            rng = random.Random(i)
            key = "sk-or-v1-" + "".join(rng.choice("0123456789abcdef") for _ in range(64))
            self.assertIsNone(providers.placeholder_reason(key))

    def test_scan_drops_placeholders_and_can_report_them(self):
        text = f"OPENAI={KEYS['openai']}\nGOOGLE=AIzaSy{'0' * 33}\n"
        found = providers.scan(text)
        self.assertEqual([f["key"] for f in found], [KEYS["openai"]])
        tagged = providers.scan(text, with_placeholders=True)
        self.assertEqual(len(tagged), 2)
        self.assertEqual(tagged[1]["placeholder"], "repeated character run")

    def test_tester_reports_the_placeholder_reason(self):
        import tester
        result = tester.check_api_key("sk-proj-tu_openai_api_key_aqui")
        self.assertEqual(result.outcome, providers.INVALID)
        self.assertIn("placeholder", result.reason)

    def test_search_never_records_a_placeholder(self):
        import search
        from sources.grepapp import GrepAppSource
        from sources import Hit
        findings = {}
        search.add_hit(findings, GrepAppSource(), Hit("a/b", ".env", "KEY=AIzaSy" + "0" * 33))
        self.assertEqual(findings, {})


class OutcomeTests(unittest.TestCase):
    def outcome(self, status, body, kind="chat"):
        return providers.outcome_of(status, body, kind)

    def test_completion_is_live(self):
        body = '{"choices":[{"message":{"content":"pong"}}]}'
        self.assertEqual(self.outcome(200, body), ("LIVE", "SUCCESS: pong"))
        anthropic = '{"content":[{"type":"text","text":"pong"}]}'
        self.assertEqual(self.outcome(200, anthropic, "anthropic")[0], "LIVE")
        google = '{"candidates":[{"content":{"parts":[{"text":"pong"}]}}]}'
        self.assertEqual(self.outcome(200, google, "google")[0], "LIVE")

    def test_200_without_text_is_inconclusive(self):
        self.assertEqual(self.outcome(200, '{"choices":[]}')[0], "INCONCLUSIVE")

    def test_401_bad_key_is_invalid(self):
        self.assertEqual(self.outcome(401, '{"error":{"message":"Incorrect API key provided"}}')[0], "INVALID")

    def test_401_deactivated_key_is_invalid(self):
        body = '{"error":{"message":"This key is deactivated. You can find your API key at..."}}'
        self.assertEqual(self.outcome(401, body)[0], "INVALID")

    def test_401_scopes_means_a_real_key(self):
        body = '{"error":{"message":"You have insufficient permissions for this operation. Missing scopes"}}'
        self.assertEqual(self.outcome(401, body)[0], "RESTRICTED")

    def test_quota_and_rate_limit_are_restricted(self):
        self.assertEqual(self.outcome(429, '{"error":{"code":"insufficient_quota"}}')[0], "RESTRICTED")
        self.assertEqual(self.outcome(402, '{"error":{"message":"Insufficient credits"}}')[0], "RESTRICTED")

    def test_rejected_model_is_inconclusive_not_invalid(self):
        for status in (400, 404, 422):
            body = '{"error":{"message":"The model \'x\' does not exist"}}'
            self.assertEqual(self.outcome(status, body)[0], "INCONCLUSIVE")

    def test_bad_key_on_a_400_is_invalid(self):
        # xAI and Google reject a wrong key with 400, not 401.
        self.assertEqual(self.outcome(400, '{"error":{"message":"Incorrect API key provided. You can obtain an API key from https://x.ai"}}')[0], "INVALID")
        self.assertEqual(self.outcome(400, '{"error":{"message":"API key not valid. Please pass a valid API key."}}')[0], "INVALID")
        # A real key with a quota problem must not be read as a bad key.
        self.assertEqual(self.outcome(429, '{"error":{"message":"You exceeded your current quota"}}')[0], "RESTRICTED")

    def test_whoami(self):
        self.assertEqual(self.outcome(200, "{}", "whoami")[0], "AUTHENTICATED")


if __name__ == "__main__":
    unittest.main()
