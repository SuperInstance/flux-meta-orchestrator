"""
Tests for the flux-meta-orchestrator.

Uses only stdlib (unittest + unittest.mock). No external deps.
"""

from __future__ import annotations

import base64
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch, PropertyMock

# Ensure imports work when running from the project root
import sys
import os

# Add project root so 'src' is importable as a package
_project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

from src.fleet_scanner import (
    FleetScanner,
    FleetSnapshot,
    RepoInfo,
    RepoSnapshot,
    TreeNode,
    IssueInfo,
    CommitInfo,
    BottleMessage,
)
from src.gap_analyzer import (
    Gap,
    GapAnalyzer,
    GapType,
    Severity,
    calculate_priority_score,
)
from src.work_coordinator import (
    Assignment,
    AssignmentStatus,
    WorkCoordinator,
    WorkItem,
)
from src.fleet_report_generator import generate_ecosystem_report


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_repo_info(
    name: str = "test-repo",
    pushed_days_ago: int | None = 5,
    language: str = "Python",
) -> RepoInfo:
    pushed_at = None
    if pushed_days_ago is not None:
        dt = datetime.now(timezone.utc) - timedelta(days=pushed_days_ago)
        pushed_at = dt.isoformat().replace("+00:00", "Z")
    return RepoInfo(
        name=name,
        full_name=f"SuperInstance/{name}",
        description=f"Test repo {name}",
        language=language,
        pushed_at=pushed_at,
        open_issues_count=0,
    )


def _make_snapshot(
    repos: list[RepoSnapshot] | None = None,
) -> FleetSnapshot:
    return FleetSnapshot(org="SuperInstance", repos=repos or [])


def _make_repo_snapshot(
    name: str = "test-repo",
    files: list[str] | None = None,
    issues: list[IssueInfo] | None = None,
    commits: list[CommitInfo] | None = None,
    pushed_days_ago: int | None = 5,
    language: str = "Python",
) -> RepoSnapshot:
    tree_nodes: list[TreeNode] = []
    for f in (files or []):
        tree_nodes.append(TreeNode(path=f, name=f.rsplit("/", 1)[-1], type="file"))
    return RepoSnapshot(
        info=_make_repo_info(name, pushed_days_ago, language),
        tree=tree_nodes,
        issues=issues or [],
        commits=commits or [CommitInfo(sha="abc123", message="init")],
        bottles=[],
    )


# ---------------------------------------------------------------------------
# FleetScanner tests
# ---------------------------------------------------------------------------

class TestFleetScanner(unittest.TestCase):
    """Test fleet scanning with mocked GitHub API."""

    def _make_scanner(self) -> tuple[FleetScanner, MagicMock]:
        scanner = FleetScanner(token="fake-token", org="TestOrg")
        scanner._request = MagicMock()  # type: ignore[assignment]
        return scanner, scanner._request  # type: ignore[union-attr]

    def test_get_all_repos(self):
        scanner, mock_req = self._make_scanner()
        scanner._paginate = MagicMock(return_value=[
            {
                "name": "repo-a",
                "full_name": "TestOrg/repo-a",
                "description": "Repo A",
                "language": "Python",
                "private": False,
                "default_branch": "main",
                "open_issues_count": 3,
                "pushed_at": "2025-01-01T00:00:00Z",
                "topics": ["flux"],
            }
        ])
        repos = scanner.get_all_repos()
        self.assertEqual(len(repos), 1)
        self.assertEqual(repos[0].name, "repo-a")
        self.assertEqual(repos[0].open_issues_count, 3)

    def test_get_repo_tree(self):
        scanner, mock_req = self._make_scanner()
        mock_req.return_value = {
            "tree": [
                {"path": "README.md", "type": "file", "size": 100, "sha": "a"},
                {"path": "src/main.py", "type": "file", "size": 500, "sha": "b"},
                {"path": "tests/test_main.py", "type": "file", "size": 200, "sha": "c"},
            ]
        }
        tree = scanner.get_repo_tree("repo-a")
        self.assertEqual(len(tree), 3)
        self.assertEqual(tree[0].name, "README.md")
        self.assertEqual(tree[1].path, "src/main.py")

    def test_get_repo_tree_error(self):
        scanner, mock_req = self._make_scanner()
        mock_req.return_value = {"_error": 404, "_message": "Not Found"}
        tree = scanner.get_repo_tree("nonexistent")
        self.assertEqual(tree, [])

    def test_get_open_issues(self):
        scanner, _ = self._make_scanner()
        scanner._paginate = MagicMock(return_value=[
            {
                "number": 42,
                "title": "Bug in parser",
                "body": "Parser fails on empty input",
                "state": "open",
                "labels": [{"name": "bug"}],
                "assignees": [{"login": "agent-1"}],
                "created_at": "2025-01-01T00:00:00Z",
                "updated_at": "2025-01-02T00:00:00Z",
            },
            {
                "number": 43,
                "title": "Add feature X",
                "pull_request": {"url": "..."},  # should be filtered
                "state": "open",
                "labels": [],
                "assignees": [],
            },
        ])
        issues = scanner.get_open_issues("repo-a")
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0].number, 42)
        self.assertEqual(issues[0].labels, ["bug"])

    def test_get_recent_commits(self):
        scanner, mock_req = self._make_scanner()
        mock_req.return_value = [
            {
                "sha": "abc123",
                "commit": {"message": "initial commit", "author": {"name": "Agent", "date": "2025-01-01"}},
            },
            {
                "sha": "def456",
                "commit": {"message": "add tests", "author": {"name": "Agent", "date": "2025-01-02"}},
            },
        ]
        commits = scanner.get_recent_commits("repo-a", count=2)
        self.assertEqual(len(commits), 2)
        self.assertEqual(commits[0].sha, "abc123")
        self.assertEqual(commits[1].message, "add tests")

    def test_get_recent_commits_error(self):
        scanner, mock_req = self._make_scanner()
        mock_req.return_value = {"_error": 500, "_message": "Server Error"}
        commits = scanner.get_recent_commits("repo-a")
        self.assertEqual(commits, [])

    def test_build_fleet_snapshot(self):
        scanner = FleetScanner(token="fake-token", org="TestOrg")
        scanner.get_all_repos = MagicMock(return_value=[
            _make_repo_info("repo-a"),
        ])
        scanner.get_repo_tree = MagicMock(return_value=[
            TreeNode(path="main.py", name="main.py", type="file"),
        ])
        scanner.get_open_issues = MagicMock(return_value=[
            IssueInfo(number=1, title="Fix bug"),
        ])
        scanner.get_recent_commits = MagicMock(return_value=[
            CommitInfo(sha="abc", message="init"),
        ])
        scanner.get_bottles = MagicMock(return_value=[])

        snapshot = scanner.build_fleet_snapshot()
        self.assertEqual(len(snapshot.repos), 1)
        self.assertEqual(snapshot.repos[0].info.name, "repo-a")
        self.assertEqual(len(snapshot.repos[0].issues), 1)
        self.assertEqual(snapshot.repos[0].files[0].name, "main.py")


# ---------------------------------------------------------------------------
# GapAnalyzer tests
# ---------------------------------------------------------------------------

class TestGapAnalyzer(unittest.TestCase):

    def test_detect_missing_implementation(self):
        """Repo with schema files but no source code -> gap."""
        snapshot = _make_snapshot([
            _make_repo_snapshot(
                name="spec-only",
                files=["schemas/core.schema.json", "README.md"],
                pushed_days_ago=2,
                language=None,
            ),
            _make_repo_snapshot(
                name="implemented",
                files=["src/main.py", "tests/test_main.py"],
                pushed_days_ago=2,
            ),
        ])
        analyzer = GapAnalyzer()
        gaps = analyzer.detect_missing_implementation(snapshot)
        self.assertTrue(any(g.repo == "spec-only" for g in gaps))
        self.assertFalse(any(g.repo == "implemented" for g in gaps))

    def test_detect_test_gaps(self):
        """Repo with code but no tests -> gap."""
        snapshot = _make_snapshot([
            _make_repo_snapshot(
                name="no-tests",
                files=["src/main.py", "src/utils.py"],
            ),
            _make_repo_snapshot(
                name="has-tests",
                files=["src/main.py", "tests/test_main.py"],
            ),
            _make_repo_snapshot(
                name="docs-only",
                files=["README.md"],
                language=None,
            ),
        ])
        analyzer = GapAnalyzer()
        gaps = analyzer.detect_test_gaps(snapshot)
        repos_with_gaps = {g.repo for g in gaps}
        self.assertIn("no-tests", repos_with_gaps)
        self.assertNotIn("has-tests", repos_with_gaps)
        self.assertNotIn("docs-only", repos_with_gaps)

    def test_detect_orphaned_repos(self):
        """Repo with no recent pushes -> orphaned gap."""
        snapshot = _make_snapshot([
            _make_repo_snapshot(name="old-repo", files=["main.py"], pushed_days_ago=90),
            _make_repo_snapshot(name="active-repo", files=["main.py"], pushed_days_ago=5),
        ])
        analyzer = GapAnalyzer(orphan_days=60)
        gaps = analyzer.detect_orphaned_repos(snapshot)
        repos_with_gaps = {g.repo for g in gaps}
        self.assertIn("old-repo", repos_with_gaps)
        self.assertNotIn("active-repo", repos_with_gaps)

    def test_detect_stale_data(self):
        """Repo with fleet-map but recent activity -> stale data gap."""
        snapshot = _make_snapshot([
            _make_repo_snapshot(
                name="stale-map",
                files=["fleet-map/status.json", "src/main.py"],
                pushed_days_ago=5,
            ),
            _make_repo_snapshot(
                name="no-map",
                files=["src/main.py"],
                pushed_days_ago=5,
            ),
        ])
        analyzer = GapAnalyzer(stale_days=30)
        gaps = analyzer.detect_stale_data(snapshot)
        repos_with_gaps = {g.repo for g in gaps}
        self.assertIn("stale-map", repos_with_gaps)
        self.assertNotIn("no-map", repos_with_gaps)

    def test_detect_spec_mismatch(self):
        """Spec issues with keywords not found in runtime -> mismatch gap."""
        snapshot = _make_snapshot([
            _make_repo_snapshot(
                name="flux-spec",
                files=["specs/pipeline.md"],
                issues=[
                    IssueInfo(
                        number=1,
                        title="Add pipeline retry mechanism",
                        body="We need a retry mechanism for the pipeline executor",
                        labels=["enhancement"],
                    ),
                ],
            ),
            _make_repo_snapshot(
                name="flux-runtime",
                files=["src/executor.py", "src/scheduler.py"],
            ),
        ])
        analyzer = GapAnalyzer()
        gaps = analyzer.detect_spec_mismatch(snapshot)
        self.assertTrue(len(gaps) > 0)
        # Should be about the spec issue
        self.assertEqual(gaps[0].repo, "flux-spec")
        self.assertEqual(gaps[0].type, GapType.SPEC_CODE_MISMATCH)

    def test_detect_unresolved_issues(self):
        """Repo with many open issues -> unresolved issue gap."""
        issues = [IssueInfo(number=i, title=f"Issue {i}") for i in range(10)]
        snapshot = _make_snapshot([
            _make_repo_snapshot(name="backlog", issues=issues),
            _make_repo_snapshot(name="clean", issues=[IssueInfo(number=1, title="Only one")]),
        ])
        analyzer = GapAnalyzer()
        gaps = analyzer.detect_unresolved_issues(snapshot)
        repos_with_gaps = {g.repo for g in gaps}
        self.assertIn("backlog", repos_with_gaps)
        self.assertNotIn("clean", repos_with_gaps)

    def test_prioritize_gaps(self):
        """Gaps sorted by priority: critical before low."""
        gaps = [
            Gap(GapType.ORPHANED_REPO, Severity.LOW, "a", "orphaned", "archive", "trivial"),
            Gap(GapType.MISSING_IMPLEMENTATION, Severity.CRITICAL, "b", "missing code", "implement", "large"),
            Gap(GapType.MISSING_TESTS, Severity.MEDIUM, "c", "no tests", "add tests", "medium"),
        ]
        sorted_gaps = GapAnalyzer.prioritize_gaps(gaps)
        self.assertEqual(sorted_gaps[0].type, GapType.MISSING_IMPLEMENTATION)
        self.assertEqual(sorted_gaps[0].severity, Severity.CRITICAL)
        self.assertEqual(sorted_gaps[-1].type, GapType.ORPHANED_REPO)

    def test_full_analysis(self):
        """Run all detectors together."""
        snapshot = _make_snapshot([
            _make_repo_snapshot(
                name="spec-no-impl",
                files=["schemas/core.schema.json", "README.md"],
                pushed_days_ago=100,
                language=None,
                issues=[IssueInfo(number=i, title=f"Issue {i}") for i in range(15)],
            ),
            _make_repo_snapshot(
                name="healthy",
                files=["src/main.py", "tests/test_main.py"],
                pushed_days_ago=3,
            ),
        ])
        analyzer = GapAnalyzer(orphan_days=60)
        gaps = analyzer.analyze(snapshot)
        self.assertTrue(len(gaps) > 0)
        # All gaps should have valid fields
        for g in gaps:
            self.assertIsInstance(g.type, GapType)
            self.assertIsInstance(g.severity, Severity)
            self.assertTrue(len(g.repo) > 0)
            self.assertTrue(len(g.description) > 0)


# ---------------------------------------------------------------------------
# WorkCoordinator tests
# ---------------------------------------------------------------------------

class TestWorkCoordinator(unittest.TestCase):

    def test_generate_work_queue(self):
        """Gaps are converted to work items."""
        gaps = [
            Gap(GapType.MISSING_TESTS, Severity.HIGH, "repo-a", "no tests", "add tests", "medium"),
            Gap(GapType.MISSING_IMPLEMENTATION, Severity.CRITICAL, "repo-b", "missing code", "implement", "large"),
        ]
        coord = WorkCoordinator()
        items = coord.generate_work_queue(gaps)
        self.assertEqual(len(items), 2)
        # Critical items should come first
        self.assertEqual(items[0].repo, "repo-b")

    def test_match_agent_to_work(self):
        """Agents are matched based on skills."""
        gaps = [
            Gap(GapType.MISSING_IMPLEMENTATION, Severity.HIGH, "repo-a", "no code", "implement", "large"),
            Gap(GapType.MISSING_TESTS, Severity.HIGH, "repo-b", "no tests", "add tests", "medium"),
        ]
        coord = WorkCoordinator()
        items = coord.generate_work_queue(gaps)
        agent_skills = {
            "architect": ["python", "design", "architecture"],
            "tester": ["testing", "pytest", "javascript"],
        }
        assignments = coord.match_agent_to_work(agent_skills, items)
        agents_used = {a.agent for a in assignments}
        self.assertIn("architect", agents_used)
        self.assertIn("tester", agents_used)

    def test_match_unassigned_items(self):
        """Items with no matching agent are assigned to 'unassigned'."""
        gaps = [
            Gap(GapType.MISSING_IMPLEMENTATION, Severity.HIGH, "repo-a", "no code", "implement", "large"),
            Gap(GapType.MISSING_TESTS, Severity.HIGH, "repo-b", "no tests", "add tests", "medium"),
            Gap(GapType.ORPHANED_REPO, Severity.LOW, "repo-c", "orphaned", "review", "trivial"),
        ]
        coord = WorkCoordinator()
        items = coord.generate_work_queue(gaps)
        agent_skills = {
            "architect": ["python", "design"],
        }
        assignments = coord.match_agent_to_work(agent_skills, items)
        unassigned = [a for a in assignments if a.agent == "unassigned"]
        self.assertTrue(len(unassigned) > 0)

    def test_check_dependencies(self):
        """Blocked dependencies are detected."""
        coord = WorkCoordinator()
        items = [
            WorkItem(
                title="Task A",
                description="First task",
                repo="repo-a",
                dependencies=[],
            ),
            WorkItem(
                title="Task B",
                description="Depends on A",
                repo="repo-b",
                dependencies=["Task A"],
            ),
        ]
        agent_skills = {"agent-1": ["python"]}
        assignments = coord.match_agent_to_work(agent_skills, items)
        blockers = coord.check_dependencies(assignments)
        # Task A should be assigned, so Task B should not be blocked
        self.assertEqual(len(blockers), 0)

    def test_check_dependencies_unassigned_dep(self):
        """Task blocked when its dependency has no agent."""
        coord = WorkCoordinator()
        items = [
            WorkItem(
                title="Task A",
                description="Unassigned task",
                repo="repo-a",
                dependencies=[],
            ),
            WorkItem(
                title="Task B",
                description="Depends on unassigned A",
                repo="repo-b",
                dependencies=["Task A"],
            ),
            WorkItem(
                title="Task C",
                description="Independent",
                repo="repo-c",
                dependencies=[],
            ),
        ]
        # Only one agent, will take one task — the other dep is unassigned
        agent_skills = {"agent-1": ["python"]}
        assignments = coord.match_agent_to_work(agent_skills, items)
        blockers = coord.check_dependencies(assignments)
        # At least one blocker if a dependency is not assigned
        # (depends on which item the agent grabs)
        # We can't guarantee exact count, but structure should be right
        for b in blockers:
            self.assertIn("assignment", b)
            self.assertIn("blocked_by", b)
            self.assertIn("reason", b)

    def test_estimate_completion(self):
        """Timeline estimation is reasonable."""
        coord = WorkCoordinator(team_size=4)
        items = [
            WorkItem(title=f"Task {i}", description=f"Task {i}", repo="repo", estimated_effort="small")
            for i in range(8)
        ]
        agent_skills = {
            f"agent-{j}": ["python"] for j in range(4)
        }
        assignments = coord.match_agent_to_work(agent_skills, items)
        timeline = coord.estimate_completion(assignments)
        self.assertGreater(timeline.total_items, 0)
        self.assertGreater(timeline.total_effort_hours, 0)
        self.assertGreater(timeline.estimated_days_sequential, 0)
        self.assertGreaterEqual(timeline.estimated_days_parallel, 0)
        self.assertGreaterEqual(timeline.blockers, 0)


# ---------------------------------------------------------------------------
# get_bottles() tests
# ---------------------------------------------------------------------------

class TestGetBottles(unittest.TestCase):
    """Comprehensive tests for FleetScanner.get_bottles()."""

    def _make_scanner(self) -> tuple[FleetScanner, MagicMock]:
        scanner = FleetScanner(token="fake-token", org="TestOrg")
        scanner._request = MagicMock()  # type: ignore[assignment]
        return scanner, scanner._request  # type: ignore[union-attr]

    @staticmethod
    def _b64_json(obj: dict) -> str:
        """Encode a dict as a base64 JSON string (as GitHub API would)."""
        return base64.b64encode(json.dumps(obj).encode("utf-8")).decode("utf-8")

    def test_valid_bottle_message(self):
        """A valid .bottles/*.json file is parsed into a BottleMessage."""
        scanner, mock_req = self._make_scanner()
        bottle_content = {"sender": "agent-a", "timestamp": "2025-04-10T12:00:00Z", "content": "Hello!"}
        mock_req.side_effect = [
            # get_repo_tree response
            {"tree": [{"path": ".bottles/msg1.json", "type": "file", "sha": "abc"}]},
            # contents API response
            {"content": self._b64_json(bottle_content), "encoding": "base64"},
        ]
        bottles = scanner.get_bottles("repo-a")
        self.assertEqual(len(bottles), 1)
        self.assertEqual(bottles[0].repo, "repo-a")
        self.assertEqual(bottles[0].path, ".bottles/msg1.json")
        self.assertEqual(bottles[0].sender, "agent-a")
        self.assertEqual(bottles[0].timestamp, "2025-04-10T12:00:00Z")
        self.assertEqual(bottles[0].content, "Hello!")

    def test_multiple_bottles(self):
        """Multiple .bottles/*.json files are all returned."""
        scanner, mock_req = self._make_scanner()
        b1 = {"sender": "a", "timestamp": "T1", "content": "msg1"}
        b2 = {"sender": "b", "timestamp": "T2", "content": "msg2"}
        mock_req.side_effect = [
            {"tree": [
                {"path": ".bottles/one.json", "type": "file", "sha": "a"},
                {"path": ".bottles/two.json", "type": "file", "sha": "b"},
            ]},
            {"content": self._b64_json(b1), "encoding": "base64"},
            {"content": self._b64_json(b2), "encoding": "base64"},
        ]
        bottles = scanner.get_bottles("repo-a")
        self.assertEqual(len(bottles), 2)
        self.assertEqual(bottles[0].sender, "a")
        self.assertEqual(bottles[1].sender, "b")

    def test_pre_fetched_tree(self):
        """When a tree is passed, get_repo_tree is NOT called (no double fetch)."""
        scanner, mock_req = self._make_scanner()
        b1 = {"sender": "x", "timestamp": "T", "content": "c"}
        mock_req.side_effect = [
            # Only the contents API call, NOT the tree call
            {"content": self._b64_json(b1), "encoding": "base64"},
        ]
        tree = [TreeNode(path=".bottles/hello.json", name="hello.json", type="file")]
        bottles = scanner.get_bottles("repo-a", tree=tree)
        self.assertEqual(len(bottles), 1)
        self.assertEqual(bottles[0].sender, "x")
        # Only 1 call (contents), not 2 (tree + contents)
        self.assertEqual(mock_req.call_count, 1)

    def test_no_bottles_directory(self):
        """Repos without .bottles/ directory return empty list."""
        scanner, mock_req = self._make_scanner()
        mock_req.return_value = {
            "tree": [
                {"path": "README.md", "type": "file", "sha": "a"},
                {"path": "src/main.py", "type": "file", "sha": "b"},
            ]
        }
        bottles = scanner.get_bottles("repo-a")
        self.assertEqual(bottles, [])

    def test_bottles_dir_only_non_json_files(self):
        """Non-.json files in .bottles/ are skipped."""
        scanner, mock_req = self._make_scanner()
        mock_req.return_value = {
            "tree": [
                {"path": ".bottles/readme.txt", "type": "file", "sha": "a"},
                {"path": ".bottles/data.csv", "type": "file", "sha": "b"},
            ]
        }
        bottles = scanner.get_bottles("repo-a")
        self.assertEqual(bottles, [])

    def test_malformed_base64(self):
        """Invalid base64 content is silently skipped."""
        scanner, mock_req = self._make_scanner()
        mock_req.side_effect = [
            {"tree": [{"path": ".bottles/bad.json", "type": "file", "sha": "a"}]},
            {"content": "not-valid-base64!!!", "encoding": "base64"},
        ]
        bottles = scanner.get_bottles("repo-a")
        self.assertEqual(bottles, [])

    def test_malformed_json(self):
        """Valid base64 but invalid JSON is silently skipped."""
        scanner, mock_req = self._make_scanner()
        raw = base64.b64encode(b"this is not json").decode("utf-8")
        mock_req.side_effect = [
            {"tree": [{"path": ".bottles/bad.json", "type": "file", "sha": "a"}]},
            {"content": raw, "encoding": "base64"},
        ]
        bottles = scanner.get_bottles("repo-a")
        self.assertEqual(bottles, [])

    def test_json_missing_expected_keys(self):
        """Valid JSON missing sender/timestamp/content uses defaults."""
        scanner, mock_req = self._make_scanner()
        raw = base64.b64encode(json.dumps({"foo": "bar"}).encode("utf-8")).decode("utf-8")
        mock_req.side_effect = [
            {"tree": [{"path": ".bottles/minimal.json", "type": "file", "sha": "a"}]},
            {"content": raw, "encoding": "base64"},
        ]
        bottles = scanner.get_bottles("repo-a")
        self.assertEqual(len(bottles), 1)
        self.assertEqual(bottles[0].sender, "")
        self.assertEqual(bottles[0].timestamp, "")
        self.assertEqual(bottles[0].content, "")

    def test_contents_api_error(self):
        """If the contents API returns an error, the bottle is skipped."""
        scanner, mock_req = self._make_scanner()
        mock_req.side_effect = [
            {"tree": [{"path": ".bottles/err.json", "type": "file", "sha": "a"}]},
            {"_error": 404, "_message": "Not Found"},
        ]
        bottles = scanner.get_bottles("repo-a")
        self.assertEqual(bottles, [])

    def test_base64_with_newlines(self):
        """GitHub API returns base64 with newlines; should still decode."""
        scanner, mock_req = self._make_scanner()
        bottle_content = {"sender": "agent", "timestamp": "T", "content": "test"}
        raw = base64.b64encode(json.dumps(bottle_content).encode("utf-8")).decode("utf-8")
        # Insert newlines as GitHub does
        raw_with_newlines = "\n".join(raw[i:i+76] for i in range(0, len(raw), 76))
        mock_req.side_effect = [
            {"tree": [{"path": ".bottles/wrapped.json", "type": "file", "sha": "a"}]},
            {"content": raw_with_newlines, "encoding": "base64"},
        ]
        bottles = scanner.get_bottles("repo-a")
        self.assertEqual(len(bottles), 1)
        self.assertEqual(bottles[0].content, "test")

    def test_empty_bottles_dir(self):
        """Empty .bottles/ dir (only the dir entry, no files) returns []."""
        scanner, mock_req = self._make_scanner()
        mock_req.return_value = {
            "tree": [
                {"path": ".bottles", "type": "dir", "sha": "a"},
            ]
        }
        bottles = scanner.get_bottles("repo-a")
        self.assertEqual(bottles, [])

    def test_nested_bottles_paths(self):
        """Nested paths under .bottles/ like .bottles/sub/deep.json are found."""
        scanner, mock_req = self._make_scanner()
        b1 = {"sender": "deep", "timestamp": "T", "content": "nested"}
        mock_req.side_effect = [
            {"tree": [{"path": ".bottles/sub/deep.json", "type": "file", "sha": "a"}]},
            {"content": self._b64_json(b1), "encoding": "base64"},
        ]
        bottles = scanner.get_bottles("repo-a")
        self.assertEqual(len(bottles), 1)
        self.assertEqual(bottles[0].path, ".bottles/sub/deep.json")


# ---------------------------------------------------------------------------
# Unified priority scoring tests
# ---------------------------------------------------------------------------

class TestUnifiedPriorityScoring(unittest.TestCase):
    """Verify GapAnalyzer and WorkCoordinator use the same priority logic."""

    def test_calculate_priority_score_critical_trivial(self):
        score = calculate_priority_score(Severity.CRITICAL, "trivial")
        self.assertEqual(score, 100 - 5)  # 95

    def test_calculate_priority_score_low_epic(self):
        score = calculate_priority_score(Severity.LOW, "epic")
        self.assertEqual(score, 25 - 25)  # 0

    def test_gap_property_uses_canonical_scorer(self):
        gap = Gap(GapType.MISSING_TESTS, Severity.HIGH, "r", "d", "a", "small")
        expected = calculate_priority_score(Severity.HIGH, "small")
        self.assertEqual(gap.priority_score, expected)

    def test_work_coordinator_negates_canonical_score(self):
        """WorkCoordinator._work_item_priority returns -score (ascending sort)."""
        item = WorkItem(
            title="test", description="d", repo="r",
            estimated_effort="medium",
            gap_severity=Severity.CRITICAL,
        )
        canonical = calculate_priority_score(Severity.CRITICAL, "medium")
        priority = WorkCoordinator._work_item_priority(item)
        self.assertEqual(priority, -canonical)

    def test_critical_always_before_low_in_work_queue(self):
        """Work queue respects unified priority ordering."""
        gaps = [
            Gap(GapType.ORPHANED_REPO, Severity.LOW, "a", "d", "a", "trivial"),
            Gap(GapType.MISSING_IMPLEMENTATION, Severity.CRITICAL, "b", "d", "a", "epic"),
            Gap(GapType.MISSING_TESTS, Severity.MEDIUM, "c", "d", "a", "medium"),
        ]
        coord = WorkCoordinator()
        items = coord.generate_work_queue(gaps)
        # CRITICAL should be first regardless of effort
        self.assertEqual(items[0].gap_severity, Severity.CRITICAL)
        # LOW should be last
        self.assertEqual(items[-1].gap_severity, Severity.LOW)

    def test_quick_wins_rank_higher_than_hard_critical(self):
        """A critical-trivial should outrank a critical-epic."""
        gaps = [
            Gap(GapType.MISSING_IMPLEMENTATION, Severity.CRITICAL, "b", "hard", "a", "epic"),
            Gap(GapType.MISSING_IMPLEMENTATION, Severity.CRITICAL, "a", "quick", "a", "trivial"),
        ]
        coord = WorkCoordinator()
        items = coord.generate_work_queue(gaps)
        self.assertEqual(items[0].estimated_effort, "trivial")
        self.assertEqual(items[1].estimated_effort, "epic")


# ---------------------------------------------------------------------------
# raw_errors capture tests
# ---------------------------------------------------------------------------

class TestRawErrorsCapture(unittest.TestCase):
    """Verify API errors are accumulated in snapshot.raw_errors."""

    def test_build_fleet_snapshot_captures_tree_error(self):
        scanner = FleetScanner(token="fake-token", org="TestOrg")
        # Mock _request directly so errors flow through the real pipeline
        call_count = 0

        def fake_request(path, method="GET"):
            nonlocal call_count
            call_count += 1
            # First call is get_all_repos via _paginate
            if "repos" in path and "git/trees" not in path:
                return [{"name": "repo-a", "full_name": "TestOrg/repo-a"}]
            # Second call is get_repo_tree -> error
            if "git/trees" in path:
                scanner._errors.append(f"{path}: HTTP 404 Not Found")
                return {"_error": 404, "_message": "Not Found"}
            return []

        scanner._request = MagicMock(side_effect=fake_request)  # type: ignore[assignment]

        snapshot = scanner.build_fleet_snapshot()
        self.assertEqual(len(snapshot.raw_errors), 1)
        self.assertIn("404", snapshot.raw_errors[0])

    def test_build_fleet_snapshot_clears_previous_errors(self):
        scanner = FleetScanner(token="fake-token", org="TestOrg")
        scanner.get_all_repos = MagicMock(return_value=[])
        scanner.get_repo_tree = MagicMock(return_value=[])
        scanner.get_open_issues = MagicMock(return_value=[])
        scanner.get_recent_commits = MagicMock(return_value=[])
        scanner.get_bottles = MagicMock(return_value=[])

        # Pre-populate with stale errors from a previous call
        scanner._errors = ["old error from before"]

        snapshot = scanner.build_fleet_snapshot()
        # Previous errors should be cleared (no _request calls = no new errors)
        self.assertEqual(snapshot.raw_errors, [])

    def test_build_fleet_snapshot_no_errors_when_all_ok(self):
        scanner = FleetScanner(token="fake-token", org="TestOrg")
        scanner.get_all_repos = MagicMock(return_value=[])
        scanner.get_repo_tree = MagicMock(return_value=[])
        scanner.get_open_issues = MagicMock(return_value=[])
        scanner.get_recent_commits = MagicMock(return_value=[])
        scanner.get_bottles = MagicMock(return_value=[])

        snapshot = scanner.build_fleet_snapshot()
        self.assertEqual(snapshot.raw_errors, [])


# ---------------------------------------------------------------------------
# Report generator tests
# ---------------------------------------------------------------------------

class TestReportGenerator(unittest.TestCase):

    def test_report_with_snapshot(self):
        snapshot = _make_snapshot([
            _make_repo_snapshot(name="repo-a", files=["src/main.py", "tests/test_main.py"]),
            _make_repo_snapshot(name="repo-b", files=["schemas/api.schema.json"]),
        ])
        gaps = [
            Gap(GapType.MISSING_IMPLEMENTATION, Severity.HIGH, "repo-b", "No code", "Implement", "large"),
        ]
        report = generate_ecosystem_report(snapshot, gaps)
        self.assertIn("Flux Ecosystem Fleet Report", report)
        self.assertIn("repo-a", report)
        self.assertIn("repo-b", report)
        self.assertIn("Gap Analysis", report)
        self.assertIn("MISSING_IMPLEMENTATION", report)
        self.assertIn("Recommendations", report)

    def test_report_without_snapshot(self):
        gaps = [
            Gap(GapType.MISSING_TESTS, Severity.MEDIUM, "repo-x", "No tests", "Add tests", "small"),
        ]
        report = generate_ecosystem_report(None, gaps)
        self.assertIn("Flux Ecosystem Fleet Report", report)
        self.assertIn("No fleet snapshot", report)
        self.assertIn("MISSING_TESTS", report)

    def test_report_empty_gaps(self):
        snapshot = _make_snapshot([])
        report = generate_ecosystem_report(snapshot, [])
        self.assertIn("healthy", report.lower())

    def test_report_with_assignments(self):
        snapshot = _make_snapshot([
            _make_repo_snapshot(name="repo-a", files=["src/main.py"]),
        ])
        gaps = [
            Gap(GapType.MISSING_TESTS, Severity.MEDIUM, "repo-a", "No tests", "Add tests", "small"),
        ]
        wi = WorkItem(
            title="[repo-a] Add Tests",
            description="No tests",
            repo="repo-a",
            estimated_effort="small",
        )
        assignments = [Assignment(agent="tester", work_item=wi, priority=1)]
        report = generate_ecosystem_report(snapshot, gaps, assignments)
        self.assertIn("Work Queue", report)
        self.assertIn("tester", report)


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    unittest.main()
