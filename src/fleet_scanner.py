"""
Fleet Scanner — reads the entire SuperInstance fleet state via GitHub API.

Provides a unified view of all repos, their file trees, open issues,
recent commits, and bottle messages. Produces a FleetSnapshot for
downstream analysis by GapAnalyzer and WorkCoordinator.
"""

from __future__ import annotations

import json
import os
import urllib.request
import urllib.error
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

@dataclass
class RepoInfo:
    """High-level metadata for a single fleet repo."""
    name: str
    full_name: str
    description: str = ""
    language: str = ""
    private: bool = False
    default_branch: str = "main"
    open_issues_count: int = 0
    pushed_at: Optional[str] = None  # ISO-8601
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    size_kb: int = 0
    topics: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class TreeNode:
    """A single entry in a repo file tree."""
    path: str
    name: str
    type: str  # "file" | "dir" | "submodule"
    size: int = 0
    sha: str = ""


@dataclass
class IssueInfo:
    """An open issue on a repo."""
    number: int
    title: str
    body: str = ""
    state: str = "open"
    labels: list[str] = field(default_factory=list)
    assignees: list[str] = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""


@dataclass
class CommitInfo:
    """A commit on a repo."""
    sha: str
    message: str = ""
    author: str = ""
    date: str = ""


@dataclass
class BottleMessage:
    """A bottle message found in a repo (convention: .bottles/ dir)."""
    repo: str
    path: str
    sender: str = ""
    timestamp: str = ""
    content: str = ""


@dataclass
class RepoSnapshot:
    """Comprehensive snapshot of a single repo."""
    info: RepoInfo
    tree: list[TreeNode] = field(default_factory=list)
    issues: list[IssueInfo] = field(default_factory=list)
    commits: list[CommitInfo] = field(default_factory=list)
    bottles: list[BottleMessage] = field(default_factory=list)

    @property
    def files(self) -> list[TreeNode]:
        return [n for n in self.tree if n.type == "file"]

    @property
    def directories(self) -> list[TreeNode]:
        return [n for n in self.tree if n.type == "dir"]

    @property
    def has_tests(self) -> bool:
        return any(
            "test" in f.path.lower() and f.type == "file"
            for f in self.tree
        )

    @property
    def has_readme(self) -> bool:
        return any(
            f.name.lower().startswith("readme")
            for f in self.tree
        )

    @property
    def has_source_code(self) -> bool:
        code_exts = {".py", ".js", ".ts", ".go", ".rs", ".java", ".rb", ".sh"}
        return any(
            any(f.name.endswith(ext) for ext in code_exts)
            for f in self.tree
            if f.type == "file"
        )

    @property
    def days_since_push(self) -> Optional[int]:
        if not self.info.pushed_at:
            return None
        try:
            last = datetime.fromisoformat(
                self.info.pushed_at.replace("Z", "+00:00")
            )
            now = datetime.now(last.tzinfo)
            return (now - last).days
        except (ValueError, OSError):
            return None


@dataclass
class FleetSnapshot:
    """Comprehensive state of the entire fleet."""
    org: str
    repos: list[RepoSnapshot] = field(default_factory=list)
    scanned_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    )
    raw_errors: list[str] = field(default_factory=list)

    @property
    def repo_names(self) -> list[str]:
        return [r.info.name for r in self.repos]

    @property
    def total_open_issues(self) -> int:
        return sum(len(r.issues) for r in self.repos)

    def repo_by_name(self, name: str) -> Optional[RepoSnapshot]:
        for r in self.repos:
            if r.info.name == name:
                return r
        return None


# ---------------------------------------------------------------------------
# FleetScanner
# ---------------------------------------------------------------------------

class FleetScanner:
    """
    Scans the SuperInstance organisation fleet via the GitHub REST API.

    Parameters
    ----------
    token : str
        GitHub personal-access token (needs ``repo`` scope).
    org : str
        GitHub organisation / user name.  Default ``SuperInstance``.
    base_url : str
        GitHub API root.
    """

    def __init__(
        self,
        token: str,
        org: str = "SuperInstance",
        base_url: str = "https://api.github.com",
    ) -> None:
        self.token = token
        self.org = org
        self.base_url = base_url.rstrip("/")
        self._errors: list[str] = []
        self._headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github.v3+json",
            "User-Agent": "flux-meta-orchestrator/1.0",
        }

    # -- low-level helpers --------------------------------------------------

    def _request(self, path: str, method: str = "GET") -> Any:
        """Make an authenticated GitHub API request."""
        url = f"{self.base_url}/{path.lstrip('/')}"
        req = urllib.request.Request(url, headers=self._headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            self._errors.append(f"{path}: HTTP {exc.code} {exc.reason}")
            return {"_error": exc.code, "_message": exc.reason}
        except Exception as exc:
            self._errors.append(f"{path}: {exc}")
            return {"_error": -1, "_message": str(exc)}

    def _paginate(self, path: str) -> list[dict[str, Any]]:
        """Iterate through paginated list endpoints."""
        results: list[dict[str, Any]] = []
        page = 1
        per_page = 100
        while True:
            sep = "&" if "?" in path else "?"
            url = f"{path}{sep}per_page={per_page}&page={page}"
            data = self._request(url)
            if isinstance(data, dict) and "_error" in data:
                break
            if not isinstance(data, list):
                break
            if not data:
                break
            results.extend(data)
            if len(data) < per_page:
                break
            page += 1
        return results

    # -- public API ---------------------------------------------------------

    def get_all_repos(self) -> list[RepoInfo]:
        """Return metadata for every repo in the org."""
        raw = self._paginate(f"/orgs/{self.org}/repos")
        repos: list[RepoInfo] = []
        for r in raw:
            repos.append(RepoInfo(
                name=r.get("name", ""),
                full_name=r.get("full_name", ""),
                description=r.get("description", "") or "",
                language=r.get("language", "") or "",
                private=r.get("private", False),
                default_branch=r.get("default_branch", "main"),
                open_issues_count=r.get("open_issues_count", 0),
                pushed_at=r.get("pushed_at"),
                created_at=r.get("created_at"),
                updated_at=r.get("updated_at"),
                size_kb=r.get("size", 0),
                topics=r.get("topics", []) or [],
                raw=r,
            ))
        return repos

    def get_repo_tree(self, repo_name: str) -> list[TreeNode]:
        """Return the recursive file tree of *repo_name*."""
        data = self._request(
            f"/repos/{self.org}/{repo_name}/git/trees/main?recursive=1"
        )
        if isinstance(data, dict) and "_error" in data:
            return []
        tree_raw = data.get("tree", []) if isinstance(data, dict) else []
        nodes: list[TreeNode] = []
        for entry in tree_raw:
            nodes.append(TreeNode(
                path=entry.get("path", ""),
                name=entry["path"].rsplit("/", 1)[-1] if "/" in entry.get("path", "") else entry.get("path", ""),
                type=entry.get("type", "file"),
                size=entry.get("size", 0),
                sha=entry.get("sha", ""),
            ))
        return nodes

    def get_open_issues(self, repo_name: str) -> list[IssueInfo]:
        """Return open issues (not PRs) for *repo_name*."""
        raw = self._paginate(
            f"/repos/{self.org}/{repo_name}/issues?state=open"
        )
        issues: list[IssueInfo] = []
        for i in raw:
            # skip pull-requests
            if "pull_request" in i:
                continue
            issues.append(IssueInfo(
                number=i.get("number", 0),
                title=i.get("title", ""),
                body=i.get("body", "") or "",
                state=i.get("state", "open"),
                labels=[l.get("name", "") for l in (i.get("labels") or [])],
                assignees=[
                    a.get("login", "") for a in (i.get("assignees") or [])
                ],
                created_at=i.get("created_at", ""),
                updated_at=i.get("updated_at", ""),
            ))
        return issues

    def get_recent_commits(
        self, repo_name: str, count: int = 10
    ) -> list[CommitInfo]:
        """Return the most recent *count* commits on the default branch."""
        data = self._request(
            f"/repos/{self.org}/{repo_name}/commits?per_page={count}"
        )
        if isinstance(data, dict) and "_error" in data:
            return []
        commits: list[CommitInfo] = []
        for c in data:
            author = c.get("commit", {}).get("author", {})
            commits.append(CommitInfo(
                sha=c.get("sha", ""),
                message=c.get("commit", {}).get("message", ""),
                author=author.get("name", ""),
                date=author.get("date", ""),
            ))
        return commits

    def get_bottles(self, repo_name: str, tree: list[TreeNode] | None = None) -> list[BottleMessage]:
        """
        Retrieve bottle messages from ``.bottles/`` directory in a repo.

        Each ``.json`` file is expected to have keys:
        ``sender``, ``timestamp``, ``content``.

        Parameters
        ----------
        repo_name : str
            Repository name.
        tree : list[TreeNode] or None
            Pre-fetched file tree. If None, the tree is fetched
            automatically via ``get_repo_tree()``.
        """
        if tree is None:
            tree = self.get_repo_tree(repo_name)
        bottles: list[BottleMessage] = []
        for node in tree:
            if not node.path.startswith(".bottles/"):
                continue
            if not node.path.endswith(".json"):
                continue
            content_raw = self._request(
                f"/repos/{self.org}/{repo_name}/contents/{node.path}"
            )
            if isinstance(content_raw, dict) and "_error" in content_raw:
                continue
            # content is base64-encoded
            import base64
            try:
                b64 = content_raw.get("content", "")
                decoded = base64.b64decode(b64.strip()).decode("utf-8")
                obj = json.loads(decoded)
            except Exception:
                continue
            bottles.append(BottleMessage(
                repo=repo_name,
                path=node.path,
                sender=obj.get("sender", ""),
                timestamp=obj.get("timestamp", ""),
                content=obj.get("content", ""),
            ))
        return bottles

    # -- fleet-level --------------------------------------------------------

    def build_fleet_snapshot(self) -> FleetSnapshot:
        """
        Scan every repo in the org and assemble a comprehensive
        ``FleetSnapshot``.

        API errors encountered during the scan are accumulated in
        ``snapshot.raw_errors`` so callers can inspect what failed.
        """
        snapshot = FleetSnapshot(org=self.org)
        self._errors = []  # clear from any previous calls
        repos = self.get_all_repos()

        for repo in repos:
            tree = self.get_repo_tree(repo.name)
            issues = self.get_open_issues(repo.name)
            commits = self.get_recent_commits(repo.name)
            bottles = self.get_bottles(repo.name, tree=tree)

            snapshot.repos.append(RepoSnapshot(
                info=repo,
                tree=tree,
                issues=issues,
                commits=commits,
                bottles=bottles,
            ))

        snapshot.raw_errors = list(self._errors)
        snapshot.scanned_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        return snapshot
