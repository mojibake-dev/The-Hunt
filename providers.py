"""The provider registry.

One table drives everything else in this toolkit:

  * search sources turn ``seeds`` and ``search_regex`` into queries,
  * ``scan``/``classify`` name the provider of a key from its shape,
  * ``probe`` makes one minimal generation request to test whether a key
    actually returns a response.

The key patterns are taken from the gitleaks default config and from
trufflehog's detectors. The first matching pattern in PROVIDERS wins.
"""

import json
import math
import re
import time
from collections import Counter
from dataclasses import dataclass, replace
from typing import Optional

import requests

# Probe outcomes.
LIVE = "LIVE"                    # a completion came back
RESTRICTED = "RESTRICTED"        # the key is real but produced no completion
INVALID = "INVALID"              # the provider rejected the key (401), or it is disabled
INCONCLUSIVE = "INCONCLUSIVE"    # network or server error, or the probe model was rejected
AUTHENTICATED = "AUTHENTICATED"  # real token, provider has no generation probe

# Outcomes that mean "this key is real": written to the valid files.
REAL_OUTCOMES = (LIVE, AUTHENTICATED, RESTRICTED, INCONCLUSIVE)
# File name stems per outcome.
OUTCOME_FILES = {
    LIVE: "valid_keys",
    AUTHENTICATED: "valid_keys",
    RESTRICTED: "valid_keys_restricted",
    INCONCLUSIVE: "valid_keys_inconclusive",
}

MAX_TOKENS = 16
CONTEXT = 60
UNCLASSIFIED = "unclassified"

UNCLASSIFIED_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{24,}")
# A 401 whose message matches this means the key exists but is limited in some way.
REAL_KEY_RE = re.compile(
    r"(?i)\b(scopes?|permissions?|billing|quota|credits?|balance|rate limit|region|country|"
    r"organi[sz]ation|workspace|suspended?)\b"
)
MODEL_RE = re.compile(
    r"(?is)\bmodel\b.{0,200}?(not found|does not exist|unknown|not supported|no access|"
    r"not available|decommissioned|deprecat|invalid)"
)
# A message that names the key itself as wrong, whatever the status code.
KEY_REJECTED_RE = re.compile(
    r"(?i)(incorrect|invalid|not valid|expired|revoked|deactivated)\b.{0,30}\b(api[ _-]?keys?|token)s?\b"
    r"|\b(api[ _-]?keys?|token)s?\b.{0,40}\b(incorrect|invalid|not valid|expired|revoked|deactivated)\b"
)


def chat(url, model, auth="bearer", headers=None):
    """An OpenAI-style chat completion probe."""
    return {"kind": "chat", "url": url, "model": model, "auth": auth, "headers": headers or {}}


@dataclass
class Provider:
    id: str
    label: str
    # Python regex. Group 1 is the key. Used by scan() on source text.
    regex: str
    # RE2-safe pattern with no lookarounds, for Sourcegraph and grep.app.
    search_regex: str
    # Literal prefixes used to seed GitHub code search.
    seeds: tuple
    probe: Optional[dict] = None
    # If set, the line holding the match must also match this (cuts false positives).
    anchor: Optional[str] = None
    # False when the shape alone is too generic to name a bare key.
    classifiable: bool = True

    def __post_init__(self):
        self.compiled = re.compile(self.regex)
        self.anchor_re = re.compile(self.anchor) if self.anchor else None


PROVIDERS = [
    Provider(
        "openai", "OpenAI",
        r"(sk-(?:(?:proj|svcacct|admin|service)-[A-Za-z0-9_-]+|[a-zA-Z0-9]{20})T3BlbkFJ[A-Za-z0-9_-]+)",
        r"sk-(proj|svcacct|admin|service)-[A-Za-z0-9_-]+T3BlbkFJ[A-Za-z0-9_-]+",
        ("sk-proj-", "sk-svcacct-", "sk-admin-"),
        chat("https://api.openai.com/v1/chat/completions", "gpt-4o-mini"),
    ),
    Provider(
        "anthropic", "Anthropic",
        r"(sk-ant-(?:api03|admin01)-[A-Za-z0-9_-]{93}AA)",
        r"sk-ant-(api03|admin01)-[A-Za-z0-9_-]+AA",
        ("sk-ant-api03-", "sk-ant-admin01-"),
        chat("https://api.anthropic.com/v1/messages", "claude-haiku-5-5", "x-api-key",
             {"anthropic-version": "2023-06-01"}),
    ),
    Provider(
        "openrouter", "OpenRouter",
        r"(sk-or-v1-[0-9a-f]{64})(?![0-9a-f])",
        r"sk-or-v1-[0-9a-f]+",
        ("sk-or-v1-",),
        chat("https://openrouter.ai/api/v1/chat/completions", "openai/gpt-4o-mini"),
    ),
    Provider(
        "groq", "Groq",
        r"(gsk_[a-zA-Z0-9]{52})(?![a-zA-Z0-9])",
        r"gsk_[a-zA-Z0-9]{52}",
        ("gsk_",),
        chat("https://api.groq.com/openai/v1/chat/completions", "llama-3.1-8b-instant"),
    ),
    Provider(
        "xai", "xAI",
        r"(xai-[0-9A-Za-z_]{80})(?![0-9A-Za-z_])",
        r"xai-[0-9A-Za-z_]{80}",
        ("xai-",),
        chat("https://api.x.ai/v1/chat/completions", "grok-4.3"),
    ),
    Provider(
        "deepseek", "DeepSeek",
        r"(sk-[a-z0-9]{32})(?![a-z0-9])",
        r"sk-[a-z0-9]{32}",
        ("deepseek",),
        chat("https://api.deepseek.com/chat/completions", "deepseek-flash"),
        # Other providers issue sk- keys of the same shape, so claim one only on a
        # line that names DeepSeek.
        anchor=r"(?i)deepseek",
    ),
    Provider(
        "google", "Google Gemini",
        r"(AIzaSy[A-Za-z0-9_-]{33})(?![A-Za-z0-9_-])",
        r"AIzaSy[A-Za-z0-9_-]{33}",
        ("AIzaSy",),
        # The key travels in the query string for this API.
        {"kind": "google", "url": "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}",
         "model": "gemini-2.5-flash-lite"},
    ),
    Provider(
        "huggingface", "Hugging Face",
        r"(hf_[a-zA-Z0-9]{34})(?![a-zA-Z0-9])",
        r"hf_[a-zA-Z0-9]{34}",
        ("hf_",),
        # A Hugging Face token does not call a generation API; whoami is the test.
        {"kind": "whoami", "url": "https://huggingface.co/api/whoami-v2", "auth": "bearer"},
    ),
    Provider(
        "fireworks", "Fireworks",
        r"(fw_[a-zA-Z0-9]{20,40})(?![a-zA-Z0-9])",
        r"fw_[a-zA-Z0-9]{20,40}",
        ("fw_",),
        chat("https://api.fireworks.ai/inference/v1/chat/completions",
             "accounts/fireworks/models/glm-5p3-flash"),
    ),
    Provider(
        "cohere", "Cohere",
        # Key must sit on the same line as the word "cohere" or the CO_API_KEY name.
        r"(?i)(?:cohere|CO_API_KEY)[\w.\- \t]{0,40}[`'\"\s]{0,3}(?:=|>|:{1,3}=|\|\||:|=>|\?=|,)[`'\"\s=]{0,5}([a-zA-Z0-9]{40})(?![a-zA-Z0-9])",
        r"(?i)(?:cohere|CO_API_KEY)[\w\-. \t]{0,60}[a-zA-Z0-9]{40}",
        ("cohere", "CO_API_KEY"),
        chat("https://api.cohere.com/v2/chat", "command-r7b-12-2024"),
        # A bare 40 character string is too generic to name a provider.
        classifiable=False,
    ),
]

PROVIDER_IDS = [p.id for p in PROVIDERS]


def get_provider(provider_id: str) -> Provider:
    for provider in PROVIDERS:
        if provider.id == provider_id:
            return provider
    raise KeyError(provider_id)


def select_providers(names) -> list:
    """Resolve a list of provider ids, or 'all', to Provider objects."""
    names = list(names)
    if "all" in names:
        return list(PROVIDERS)
    unknown = [n for n in names if n not in PROVIDER_IDS]
    if unknown:
        raise ValueError(f"unknown provider(s): {', '.join(unknown)}")
    return [get_provider(n) for n in names]


def _overlaps(spans, start, end):
    return any(start < e and s < end for s, e in spans)


def _record(provider_id, key, context):
    return {"provider": provider_id, "key": key, "context": context}


# A key whose shape is right but whose value is a pattern (a placeholder in
# documentation, a test fixture, an example) is not a secret. These checks
# are structural and offline; they never decide on their own that a key is
# real, only that it is too regular to be one.
# Random hex (OpenRouter) tops out near 4.0 bits/char by alphabet alone, so
# the floor sits below what sampling noise costs a short random body.
PLACEHOLDER_ENTROPY = 3.5     # bits per character; random base62 is about 5.9
PLACEHOLDER_RUN = re.compile(r"(.)\1{7,}")
PLACEHOLDER_SEQUENCE = re.compile(r"0123456789|123456789|9876543210|abcdef0123456789|abcdefghijklmnop|zyxwvutsrqponmlk")
PLACEHOLDER_WORDS = re.compile(
    r"(?i)(api[_-]?key|secret|pass(word)?|token|placeholder|example|sample|dummy|fake|"
    r"redacted|integration|test|your|tu_|aqui|xxxx|yyyy|zzzz|notreal|changeme|insert|here)")
# Fixed prefixes are structure the provider chose, not entropy the holder did.
KEY_PREFIXES = ("sk-ant-api03-", "sk-ant-admin01-", "sk-proj-", "sk-svcacct-", "sk-admin-",
                "sk-service-", "sk-or-v1-", "gsk_", "xai-", "AIzaSy", "hf_", "fw_", "sk-")
KEY_MARKERS = ("T3BlbkFJ",)


def entropy(text: str) -> float:
    """Shannon entropy in bits per character."""
    if not text:
        return 0.0
    return -sum(count / len(text) * math.log2(count / len(text))
                for count in Counter(text).values())


def placeholder_reason(key: str) -> Optional[str]:
    """Why a key-shaped string is too regular to be a real key, or None."""
    if not key:
        return None
    if PLACEHOLDER_RUN.search(key):
        return "repeated character run"
    if PLACEHOLDER_SEQUENCE.search(key):
        return "digit or alphabet sequence"
    if PLACEHOLDER_WORDS.search(key):
        return "placeholder phrase"
    body = key
    for prefix in KEY_PREFIXES:
        if body.startswith(prefix):
            body = body[len(prefix):]
            break
    for marker in KEY_MARKERS:
        body = body.replace(marker, "")
    if len(body) >= 16 and entropy(body) < PLACEHOLDER_ENTROPY:
        return f"low entropy ({entropy(body):.2f} bits/char)"
    return None


def scan(text: str, with_unclassified: bool = True, with_placeholders: bool = False) -> list:
    """Find every provider key in ``text``.

    Returns dicts with ``provider``, ``key`` and a short ``context`` in which
    the key itself is replaced by ``<key>``. Placeholders (shape right, value
    a pattern) are dropped unless ``with_placeholders`` asks for them, in
    which case they carry a ``placeholder`` reason.
    """
    claimed, found = [], []
    for provider in PROVIDERS:
        for match in provider.compiled.finditer(text):
            start, end = match.span(1)
            if _overlaps(claimed, start, end):
                continue
            if provider.anchor_re:
                line_start = text.rfind("\n", 0, start) + 1
                line_end = text.find("\n", start)
                line_end = len(text) if line_end < 0 else line_end
                if not provider.anchor_re.search(text[line_start:line_end]):
                    continue
            claimed.append((start, end))
            found.append(_found(
                provider.id, match.group(1),
                f"{text[max(0, start - CONTEXT):start]}<key>{text[end:end + CONTEXT]}",
                with_placeholders))
    if with_unclassified:
        for match in UNCLASSIFIED_RE.finditer(text):
            start, end = match.span()
            if _overlaps(claimed, start, end):
                continue
            found.append(_found(
                UNCLASSIFIED, match.group(0), f"<key>{text[end:end + CONTEXT]}",
                with_placeholders))
    return [record for record in found if record]


def _found(provider_id, key, context, with_placeholders):
    """A record, unless the key is a placeholder and they are not wanted."""
    reason = placeholder_reason(key)
    if reason and not with_placeholders:
        return None
    record = _record(provider_id, key, context)
    if reason:
        record["placeholder"] = reason
    return record


def normalize_key(value: str) -> str:
    """Accept a bare key or a "Bearer <key>", with stray quotes and spaces."""
    value = value.strip().strip("'\"")
    if value.lower().startswith("bearer "):
        value = value[7:].strip()
    return value


def classify(key: str) -> Optional[Provider]:
    """Name the provider of a bare key from its shape alone, or None.

    A placeholder is never a provider's key, so it is None here too."""
    key = normalize_key(key)
    if not key or placeholder_reason(key):
        return None
    for provider in PROVIDERS:
        if not provider.classifiable:
            continue
        if re.fullmatch(provider.regex, key):
            return provider
    return None


def _strings(data):
    """Every string under common message keys in a JSON error body."""
    out = []
    if isinstance(data, dict):
        for key, value in data.items():
            if key in ("message", "detail", "error", "title", "msg") and isinstance(value, str):
                out.append(value)
            elif isinstance(value, (dict, list)):
                out.extend(_strings(value))
    elif isinstance(data, list):
        for item in data:
            out.extend(_strings(item))
    return out


def message_of(body: str) -> str:
    try:
        data = json.loads(body) if body else {}
    except ValueError:
        return body[:300]
    parts = _strings(data)
    return " | ".join(parts)[:300] if parts else body[:300]


def _completion_text(kind: str, data) -> str:
    """Pull the generated text out of any provider's success body."""
    def first(obj, *paths):
        for path in paths:
            cur = obj
            try:
                for step in path:
                    cur = cur[step]
                if isinstance(cur, str) and cur:
                    return cur
                if isinstance(cur, list) and cur and isinstance(cur[0], dict):
                    return " ".join(p.get("text", "") for p in cur if isinstance(p, dict))
            except (KeyError, IndexError, TypeError):
                continue
        return ""
    if kind == "anthropic":
        return first(data, ("content", 0, "text"), ("completion",))
    if kind == "google":
        return first(data, ("candidates", 0, "content", "parts", 0, "text"), ("text",))
    if kind == "cohere":
        return first(data, ("message", "content", 0, "text"), ("text",))
    return first(data, ("choices", 0, "message", "content"), ("choices", 0, "text"), ("text",))


def outcome_of(status: int, body: str, kind: str = "chat") -> tuple:
    """Map a probe response to an outcome and a reason. Never raises."""
    message = " ".join(message_of(body).split())
    if status == 200:
        if kind == "whoami":
            return AUTHENTICATED, "whoami ok"
        text = _completion_text(kind, json.loads(body)) if body else ""
        if text:
            return LIVE, f"SUCCESS: {' '.join(text.split())[:100]}"
        return INCONCLUSIVE, "EMPTY_RESPONSE: HTTP 200 carried no completion text"
    if status == 401:
        if REAL_KEY_RE.search(message):
            return RESTRICTED, f"HTTP 401: {message}"
        return INVALID, f"HTTP 401: {message}"
    if KEY_REJECTED_RE.search(message):
        return INVALID, f"HTTP {status}: {message}"
    if status in (400, 404, 422):
        if MODEL_RE.search(message):
            return INCONCLUSIVE, f"MODEL_UNAVAILABLE: {message}"
        return INCONCLUSIVE, f"HTTP {status}: {message}"
    if status in (402, 403, 404, 409, 429):
        return RESTRICTED, f"HTTP {status}: {message}"
    return INCONCLUSIVE, f"HTTP {status}: {message}"


def _build_request(provider: Provider, key: str, model: str):
    probe = provider.probe
    headers = {"Content-Type": "application/json", "User-Agent": "keytheft/2.0"}
    if probe["kind"] == "google":
        url = probe["url"].format(model=model, key=key)
        body = {"contents": [{"parts": [{"text": "Reply with the single word: pong"}]}],
                "generationConfig": {"maxOutputTokens": MAX_TOKENS}}
        return url, headers, body
    auth = probe.get("auth", "bearer")
    if auth == "bearer":
        headers["Authorization"] = f"Bearer {key}"
    elif auth == "x-api-key":
        headers["x-api-key"] = key
    headers.update(probe.get("headers", {}))
    if probe["kind"] == "whoami":
        return probe["url"], headers, None
    prompt = "Reply with the single word: pong"
    if provider.id == "anthropic":
        body = {"model": model, "max_tokens": MAX_TOKENS,
                "messages": [{"role": "user", "content": prompt}]}
    elif probe["kind"] == "cohere":
        body = {"model": model, "max_tokens": MAX_TOKENS,
                "messages": [{"role": "user", "content": prompt}]}
    else:
        body = {"model": model, "max_tokens": MAX_TOKENS, "stream": False,
                "messages": [{"role": "user", "content": prompt}]}
    return probe["url"], headers, body


@dataclass
class ProbeResult:
    provider: str
    outcome: str
    reason: str

    @property
    def is_real(self) -> bool:
        return self.outcome in REAL_OUTCOMES


def probe(key: str, provider: Provider, model: str = None, session=None,
          timeout: int = 30, attempts: int = 3) -> ProbeResult:
    """Send one minimal generation request and report what came back.

    Network errors and server errors are retried; a 4xx is an answer and is
    returned at once. No URL is echoed, since one provider puts the key in it.
    """
    session = session or requests.Session()
    model = model or provider.probe.get("model", "")
    last = "NOT_ATTEMPTED"
    for attempt in range(attempts):
        try:
            url, headers, body = _build_request(provider, key, model)
            method = session.get if body is None else session.post
            response = method(url, headers=headers, json=body, timeout=timeout, allow_redirects=False)
        except requests.RequestException as error:
            last = f"NETWORK_ERROR: {type(error).__name__}"
        else:
            if response.status_code >= 500:
                last = f"HTTP {response.status_code}: {message_of(response.text)}"
            elif 300 <= response.status_code < 400:
                return ProbeResult(provider.id, INCONCLUSIVE, f"HTTP {response.status_code}: unexpected redirect")
            else:
                return ProbeResult(provider.id, *outcome_of(response.status_code, response.text, provider.probe["kind"]))
        if attempt < attempts - 1:
            time.sleep(2 * (attempt + 1))
    return ProbeResult(provider.id, INCONCLUSIVE, last)


def probe_fixture(provider: Provider, url: str) -> Provider:
    """A copy of a provider whose probe points at ``url``. For tests."""
    return replace(provider, probe={**provider.probe, "url": url})
