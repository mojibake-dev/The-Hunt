"""Default-deny allow list of repositories, organizations and direct keys.

Nothing in this toolkit tests or crawls anything unless this file names it.
If no allow list is configured, testing does not run at all.

Lines in an allow list file:

    repo:owner/name     one repository
    org:owner           every repository under this owner (user or organization)
    user:owner          the same, by a different word for the same thing
    direct:             allows the bare --key and --file modes, for keys you
                        hold directly and repos you cannot name
    repo:*  or  *       every repository (wildcard, for internal deployments)

A wildcard does NOT imply direct: --key and --file still need their own
line. Empty lines and # comments are ignored. Owner and repository names match
case-insensitively; a "github.com/" prefix on a repository name is tolerated
because different sources write it either way.
"""

import os


class AllowList:
    def __init__(self, repos=None, owners=None, direct=False, path=None, wildcard=False):
        self.repos = {repo.lower() for repo in (repos or [])}
        self.owners = {owner.lower() for owner in (owners or [])}
        self.direct = bool(direct)
        self.path = path
        self.wildcard = bool(wildcard)

    @classmethod
    def load(cls, path):
        repos, owners, direct, wildcard = [], [], False, False
        with open(path) as f:
            for raw in f:
                line = raw.split("#", 1)[0].strip()
                if not line:
                    continue
                if line == "*":
                    wildcard = True
                    continue
                kind, _, value = line.partition(":")
                kind, value = kind.strip().lower(), value.strip().lower()
                if value == "*" and kind in ("repo", "org", "user"):
                    wildcard = True
                elif kind == "repo":
                    repos.append(cls._normalize_repo(value))
                elif kind in ("org", "user"):
                    owners.append(value)
                elif kind == "direct" and not value:
                    direct = True
                else:
                    raise ValueError(f"unrecognized allow list line: {raw.strip()!r}")
        return cls(repos, owners, direct, path, wildcard)

    @staticmethod
    def _normalize_repo(name):
        name = name.lower().strip("/")
        if name.startswith("github.com/"):
            name = name[len("github.com/"):]
        return name

    def allows_repo(self, repo):
        """True only for a repository this allow list names."""
        if self.wildcard:
            return True
        repo = self._normalize_repo(repo or "")
        if not repo:
            return False
        if repo in self.repos:
            return True
        owner = repo.split("/", 1)[0]
        return owner in self.owners

    def describe(self):
        return {"Allow list file": self.path or "none configured",
                "Repositories": "ALL (wildcard)" if self.wildcard else str(len(self.repos)),
                "Organizations/users": str(len(self.owners)),
                "Direct key mode": "allowed" if self.direct else "denied"}
