"""No private-network identifiers in tracked files.

The public mirror of this branch must not name infrastructure. A committed
test can only enforce what is safe to name here: private and shared address
ranges. Hostnames, host numbers and paths specific to the deployment are
checked by a pre-push hook reading a list that lives in the clone's .git
directory and is never committed, so this file stays generic on purpose.
"""

import os
import re
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SELF = os.path.relpath(__file__, ROOT)

# RFC1918 and the shared 100.64.0.0/10 range. Generic by construction.
FORBIDDEN = [
    re.compile(r"\b10\.\d{1,3}\.\d{1,3}\.\d{1,3}\b"),
    re.compile(r"\b172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}\b"),
    re.compile(r"\b192\.168\.\d{1,3}\.\d{1,3}\b"),
    re.compile(r"\b100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b"),
]


class NoPrivateInfrastructureTest(unittest.TestCase):
    def test_tracked_files_name_no_private_addresses(self):
        try:
            result = subprocess.run(["git", "ls-files"], capture_output=True, text=True, cwd=ROOT)
        except FileNotFoundError:
            self.skipTest("git is not available (not a source checkout)")
        if result.returncode != 0:
            self.skipTest("not a git checkout (deployed copy)")
        offenders = []
        for name in result.stdout.splitlines():
            if name == SELF or not name:  # this file has to name the ranges it bans
                continue
            try:
                with open(os.path.join(ROOT, name)) as f:
                    content = f.read()
            except (OSError, UnicodeDecodeError):
                continue
            for pattern in FORBIDDEN:
                match = pattern.search(content)
                if match:
                    offenders.append(f"{name}: {match.group(0)!r}")
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
