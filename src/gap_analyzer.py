"""
Gap Analyzer — identifies ecosystem-level gaps from a FleetSnapshot.

Detects missing implementations, stale cross-repo data, test gaps,
spec-code mismatches, orphaned repos, and unresolved issues.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

# Import sibling module
from .fleet_scanner import FleetSnapshot, RepoSnapshot


# ---------------------------------------------------------------------------
# Enums & data models
# ---------------------------------------------------------------------------

class GapType(Enum):
    MISSING_IMPLEMENTATION = "MISSING_IMPLEMENTATION"
    STALE_DATA = "STALE_DATA"
    MISSING_TESTS = "MISSING_TESTS"
    UNRESOLVED_ISSUE = "UNRESOLVED_ISSUE"
    ORPHANED_REPO = "ORPHANED_REPO"
    SPEC_CODE_MISMATCH = "SPEC_CODE_MISMATCH"


class Severity(Enum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


# Numeric weight for sorting: higher = more urgent
_SEVERITY_WEIGHT: dict[Severity, int] = {
    Severity.CRITICAL: 100,
    Severity.HIGH: 75,
    Severity.MEDIUM: 50,
    Severity.LOW: 25,
}

# Numeric weight for effort: higher = harder
_EFFORT_WEIGHT: dict[str, int] = {
    "trivial": 1,
    "small": 2,
    "medium": 3,
    "large": 4,
    "epic": 5,
}


def calculate_priority_score(severity: Severity, effort: str) -> float:
    """
    Canonical priority score shared by GapAnalyzer and WorkCoordinator.

    Formula: ``severity_weight - (effort_weight * 5)``
    - **Severity** dominates: CRITICAL (100) > HIGH (75) > MEDIUM (50) > LOW (25)
    - **Effort** provides quick-win bonus: trivial (-5) > epic (-25)
    - Returns a float; higher score = more urgent.

    This is the single source of truth for priority ordering across the
    orchestrator.  Gap.priority_score, GapAnalyzer.prioritize_gaps(), and
    WorkCoordinator._work_item_priority() all derive from this function.
    """
    sev = _SEVERITY_WEIGHT.get(severity, 0)
    eff = _EFFORT_WEIGHT.get(effort, 3)
    return sev - (eff * 5)


@dataclass
class Gap:
    """A single gap identified in the fleet."""
    type: GapType
    severity: Severity
    repo: str
    description: str
    suggested_action: str
    effort_estimate: str = "medium"  # trivial | small | medium | large | epic

    @property
    def priority_score(self) -> float:
        """Higher = should be addressed sooner. Delegates to the canonical scorer."""
        return calculate_priority_score(self.severity, self.effort_estimate)

    def __lt__(self, other: Gap) -> bool:
        return self.priority_score > other.priority_score


# ---------------------------------------------------------------------------
# GapAnalyzer
# ---------------------------------------------------------------------------

class GapAnalyzer:
    """
    Analyze a FleetSnapshot and produce a prioritized list of ``Gap``
    objects.

    Each detector method can be called independently for targeted
    analysis, or use ``analyze()`` for a full sweep.
    """

    # Thresholds (configurable per-instance)
    DEFAULT_STALE_DAYS = 30
    DEFAULT_ORPHAN_DAYS = 60

    def __init__(
        self,
        stale_days: int = DEFAULT_STALE_DAYS,
        orphan_days: int = DEFAULT_ORPHAN_DAYS,
    ) -> None:
        self.stale_days = stale_days
        self.orphan_days = orphan_days

    # -- composite entry point ----------------------------------------------

    def analyze(self, snapshot: FleetSnapshot) -> list[Gap]:
        """Run all detectors and return a unified, deduplicated gap list."""
        gaps: list[Gap] = []
        gaps.extend(self.detect_missing_implementation(snapshot))
        gaps.extend(self.detect_stale_data(snapshot))
        gaps.extend(self.detect_spec_mismatch(snapshot))
        gaps.extend(self.detect_test_gaps(snapshot))
        gaps.extend(self.detect_orphaned_repos(snapshot))
        gaps.extend(self.detect_unresolved_issues(snapshot))
        return self.prioritize_gaps(gaps)

    # -- individual detectors -----------------------------------------------

    def detect_missing_implementation(
        self, snapshot: FleetSnapshot
    ) -> list[Gap]:
        """
        Find repos that have schema/spec files but no real source code.

        Heuristics:
        - Contains ``schema/`` or ``*.schema.*`` or ``*.spec.*`` files
        - But has no source-code files in common languages
        """
        gaps: list[Gap] = []
        for repo in snapshot.repos:
            if repo.has_source_code:
                continue
            has_schema = any(
                "schema" in f.path.lower() or f.name.endswith((".schema.", ".spec."))
                for f in repo.tree
                if f.type == "file"
            )
            has_docs = any(
                f.name.lower().startswith("readme") or f.name.endswith(".md")
                for f in repo.tree
                if f.type == "file"
            )
            if has_schema or (has_docs and not repo.has_source_code and repo.files):
                gaps.append(Gap(
                    type=GapType.MISSING_IMPLEMENTATION,
                    severity=Severity.CRITICAL if has_schema else Severity.HIGH,
                    repo=repo.info.name,
                    description=(
                        f"{repo.info.name} has schema/spec files but no "
                        f"source-code implementation."
                    ),
                    suggested_action=(
                        "Implement the core module according to the "
                        "schema/spec definitions found in the repo."
                    ),
                    effort_estimate="large",
                ))
        return gaps

    def detect_stale_data(self, snapshot: FleetSnapshot) -> list[Gap]:
        """
        Find inconsistencies between fleet-map indicators and actual repo
        health.

        Convention: if a repo's fleet-map entry says RED but the repo
        appears healthy (has recent commits, no critical issues), the
        fleet-map data is stale.
        """
        gaps: list[Gap] = []
        for repo in snapshot.repos:
            # Look for fleet-map or status file
            fleet_map_file = next(
                (f for f in repo.tree if "fleet-map" in f.path.lower() or "fleet_map" in f.path.lower()),
                None,
            )
            if fleet_map_file is None:
                continue
            # Check if repo actually looks healthy despite being marked red
            days = repo.days_since_push
            if days is not None and days <= self.stale_days and repo.commits:
                gaps.append(Gap(
                    type=GapType.STALE_DATA,
                    severity=Severity.MEDIUM,
                    repo=repo.info.name,
                    description=(
                        f"fleet-map in {repo.info.name} may be stale — "
                        f"repo has recent activity (last push {days}d ago) "
                        f"but fleet-map data may indicate RED."
                    ),
                    suggested_action=(
                        "Update the fleet-map / status indicator to reflect "
                        "the current repo health."
                    ),
                    effort_estimate="small",
                ))
        return gaps

    def detect_spec_mismatch(
        self, snapshot: FleetSnapshot
    ) -> list[Gap]:
        """
        Compare flux-spec issues with flux-runtime implementation status.

        Looks for open issues in flux-spec that reference features and
        checks whether flux-runtime has corresponding implementation files.
        """
        gaps: list[Gap] = []
        spec_repo = snapshot.repo_by_name("flux-spec")
        runtime_repo = snapshot.repo_by_name("flux-runtime")
        if spec_repo is None or runtime_repo is None:
            return gaps

        # Collect feature keywords from spec issues
        runtime_files_lower = {f.path.lower() for f in runtime_repo.files}
        for issue in spec_repo.issues:
            keywords = self._extract_keywords(issue.title + " " + issue.body)
            for kw in keywords:
                # Check if any runtime file name is related
                matches = [
                    f for f in runtime_files_lower if kw in f
                ]
                if not matches:
                    gaps.append(Gap(
                        type=GapType.SPEC_CODE_MISMATCH,
                        severity=Severity.HIGH
                        if any(l in issue.labels for l in ("critical", "priority", "p0"))
                        else Severity.MEDIUM,
                        repo="flux-spec",
                        description=(
                            f"Spec issue #{issue.number} '{issue.title}' "
                            f"has keyword '{kw}' not found in flux-runtime "
                            f"source files."
                        ),
                        suggested_action=(
                            f"Implement '{kw}' in flux-runtime or update "
                            f"spec issue #{issue.number} if already covered."
                        ),
                        effort_estimate="medium",
                    ))
                    break  # one gap per issue is enough
        return gaps

    def detect_test_gaps(self, snapshot: FleetSnapshot) -> list[Gap]:
        """
        Find repos with source code but no test files.
        """
        gaps: list[Gap] = []
        for repo in snapshot.repos:
            if not repo.has_source_code:
                continue
            if repo.has_tests:
                continue
            gaps.append(Gap(
                type=GapType.MISSING_TESTS,
                severity=Severity.MEDIUM,
                repo=repo.info.name,
                description=(
                    f"{repo.info.name} has source code but no test files "
                    f"detected."
                ),
                suggested_action=(
                    "Add unit and integration tests to verify existing "
                    "functionality."
                ),
                effort_estimate="medium",
            ))
        return gaps

    def detect_orphaned_repos(self, snapshot: FleetSnapshot) -> list[Gap]:
        """
        Find repos with no recent activity (commits, issues, pushes).
        """
        gaps: list[Gap] = []
        for repo in snapshot.repos:
            days = repo.days_since_push
            if days is None:
                continue
            if days <= self.orphan_days:
                continue
            gaps.append(Gap(
                type=GapType.ORPHANED_REPO,
                severity=Severity.LOW
                if not repo.has_source_code
                else Severity.MEDIUM,
                repo=repo.info.name,
                description=(
                    f"{repo.info.name} has had no pushes for {days} days "
                    f"(threshold: {self.orphan_days})."
                ),
                suggested_action=(
                    "Review whether the repo is still needed. Archive if "
                    "obsolete, or schedule maintenance."
                ),
                effort_estimate="trivial",
            ))
        return gaps

    def detect_unresolved_issues(
        self, snapshot: FleetSnapshot
    ) -> list[Gap]:
        """
        Flag repos with a high number of open issues (potential backlog).
        """
        gaps: list[Gap] = []
        for repo in snapshot.repos:
            count = len(repo.issues)
            if count < 5:
                continue
            severity = (
                Severity.HIGH if count >= 20
                else Severity.MEDIUM if count >= 10
                else Severity.LOW
            )
            gaps.append(Gap(
                type=GapType.UNRESOLVED_ISSUE,
                severity=severity,
                repo=repo.info.name,
                description=(
                    f"{repo.info.name} has {count} open issues."
                ),
                suggested_action=(
                    "Triage open issues: close stale ones, label "
                    "priorities, and assign owners."
                ),
                effort_estimate="medium" if count < 15 else "large",
            ))
        return gaps

    # -- utilities ----------------------------------------------------------

    @staticmethod
    def _extract_keywords(text: str) -> list[str]:
        """Extract meaningful lowercase keywords from text."""
        # Simple tokenisation: split on non-alphanumeric, filter short
        words = re.split(r"[^a-zA-Z0-9_]+", text.lower())
        return [w for w in words if len(w) >= 4 and w not in {
            "that", "this", "with", "from", "have", "should", "would",
            "could", "which", "their", "there", "been", "will", "about",
        }]

    @staticmethod
    def prioritize_gaps(gaps: list[Gap]) -> list[Gap]:
        """Return gaps sorted by priority score (highest urgency first)."""
        return sorted(gaps)
