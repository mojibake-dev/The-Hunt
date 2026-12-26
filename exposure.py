"""Classify how a key-shaped value is exposed, from where it sits.

A key's shape says which provider issued it. Its location says what kind
of exposure it is: a Firebase client key is embedded in apps on purpose
and restricted by rules, while the same pattern in a `.env` or a test
harness is a developer's own key, and the one in `.env` is the one that
matters. This is a rule over the path and the surrounding context, and
nothing here decides whether a key is live; the gated tester is the only
thing that does.
"""

import re

CLASSES = ("likely-live", "test-harness", "firebase-client", "template", "other")

# First match wins. Order carries meaning: a Firebase config in a test
# folder is still a Firebase client key, not a test secret.
RULES = [
    ("firebase-client", re.compile(
        r"(?i)(firebase_options|google-services\.json|GoogleService-Info\.plist|firebase)")),
    ("test-harness", re.compile(
        r"(?i)(^|/)(tests?|e2e|specs?|fixtures?|mocks?|__tests__)(/|$)|\.spec\.|\.test\.|_test\.|conftest")),
    ("template", re.compile(
        r"(?i)\.env\.(example|sample|template)|\.template$|(^|/)(examples?|samples?|demos?|docs?)(/|$)|README")),
    ("likely-live", re.compile(
        r"(?i)(^|/)(\.env(\.[^/]*)?|secrets?([./]|$)|config(/|$)|settings\.(py|js|ts|json)|"
        r"credentials[^/]*|\.npmrc|\.netrc|id_rsa|\.aws|\.gcloud|\.dockerconfigjson)"
        r"|\.env(\.[^/]*)?$")),
]


def exposure_class(path: str, context: str = "") -> str:
    """The exposure class of an occurrence, from its path and context."""
    text = f"{path or ''}\n{context or ''}"
    for name, pattern in RULES:
        if pattern.search(text):
            return name
    return "other"
