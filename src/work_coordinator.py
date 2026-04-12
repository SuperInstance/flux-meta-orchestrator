"""
Work Coordinator — plans and assigns work across the fleet.

Takes gap analysis output, generates a work queue, matches agents to
tasks, checks dependencies, and produces fleet-wide reports.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

# Import sibling modules
from .fleet_scanner import FleetSnapshot
from .gap_analyzer import Gap, GapType, Severity, calculate_priority_score


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

@dataclass
class WorkItem:
    """A unit of work to be done in the fleet."""
    title: str
    description: str
    repo: str
    estimated_effort: str = "medium"  # trivial | small | medium | large | epic
    required_skills: list[str] = field(default_factory=list)
    dependencies: list[str] = field(default_factory=list)  # other WorkItem titles
    gap_type: Optional[GapType] = None
    gap_severity: Optional[Severity] = None

    @property
    def effort_hours(self) -> int:
        """Rough hour estimate based on effort label."""
        mapping = {"trivial": 1, "small": 3, "medium": 8, "large": 24, "epic": 64}
        return mapping.get(self.estimated_effort, 8)


class AssignmentStatus:
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    BLOCKED = "blocked"
    COMPLETED = "completed"


@dataclass
class Assignment:
    """Maps an agent to a work item."""
    agent: str
    work_item: WorkItem
    priority: int = 0  # lower = higher priority
    status: str = AssignmentStatus.PENDING
    assigned_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    )
    notes: str = ""


@dataclass
class TimelineEstimate:
    """Estimated completion info for a set of assignments."""
    total_items: int = 0
    total_effort_hours: float = 0
    estimated_days_parallel: float = 0
    estimated_days_sequential: float = 0
    blockers: int = 0


# ---------------------------------------------------------------------------
# Skill definitions for agent matching
# ---------------------------------------------------------------------------

SKILL_TAXONOMY: dict[str, list[str]] = {
    "python": ["python", "backend", "api", "flask", "fastapi", "django"],
    "javascript": ["javascript", "typescript", "node", "frontend", "react", "vue"],
    "devops": ["devops", "ci", "cd", "docker", "kubernetes", "github-actions"],
    "testing": ["testing", "pytest", "jest", "unit-test", "integration-test"],
    "design": ["design", "architecture", "schema", "spec", "planning"],
    "documentation": ["documentation", "docs", "readme", "technical-writing"],
    "data": ["data", "database", "sql", "orm", "migration"],
}


# ---------------------------------------------------------------------------
# WorkCoordinator
# ---------------------------------------------------------------------------

class WorkCoordinator:
    """
    Coordinates work across the fleet based on gap analysis.

    Responsible for:
    - Generating a prioritized work queue from gaps
    - Matching agents (by skill) to work items
    - Detecting blocking dependencies
    - Estimating completion timelines
    - Generating fleet-wide status reports
    """

    def __init__(self, team_size: int = 4) -> None:
        self.team_size = team_size

    # -- work queue generation ----------------------------------------------

    def generate_work_queue(self, gaps: list[Gap]) -> list[WorkItem]:
        """
        Convert a list of gaps into a prioritized work queue.

        Each gap becomes one WorkItem with appropriate metadata.
        """
        items: list[WorkItem] = []
        for gap in gaps:
            skills = self._infer_skills(gap)
            deps = self._infer_dependencies(gap)
            items.append(WorkItem(
                title=self._gap_to_title(gap),
                description=gap.description,
                repo=gap.repo,
                estimated_effort=gap.effort_estimate,
                required_skills=skills,
                dependencies=deps,
                gap_type=gap.type,
                gap_severity=gap.severity,
            ))
        # Sort by priority: severity-driven ordering
        items.sort(key=lambda wi: self._work_item_priority(wi))
        return items

    # -- agent matching -----------------------------------------------------

    def match_agent_to_work(
        self,
        agent_skills: dict[str, list[str]],
        work_items: list[WorkItem],
    ) -> list[Assignment]:
        """
        Match agents to work items based on skill overlap.

        Parameters
        ----------
        agent_skills : dict
            ``{agent_name: [skill1, skill2, ...]}``
        work_items : list[WorkItem]
            Prioritized work queue.

        Returns
        -------
        list[Assignment]
            Best-effort assignment of agents to work items.
        """
        assignments: list[Assignment] = []
        assigned_items: set[str] = set()

        for agent, skills in agent_skills.items():
            skill_set = set(s.lower() for s in skills)
            # Expand skill aliases
            expanded: set[str] = set(skill_set)
            for s in skill_set:
                for category, aliases in SKILL_TAXONOMY.items():
                    if s in aliases or s == category:
                        expanded.update(aliases)
                        expanded.add(category)

            best_item: Optional[WorkItem] = None
            best_score = -1
            for item in work_items:
                if item.title in assigned_items:
                    continue
                item_skills = set(s.lower() for s in item.required_skills)
                overlap = len(expanded & item_skills)
                if overlap > best_score:
                    best_score = overlap
                    best_item = item

            if best_item is not None:
                assigned_items.add(best_item.title)
                priority = self._work_item_priority(best_item)
                assignments.append(Assignment(
                    agent=agent,
                    work_item=best_item,
                    priority=priority,
                ))

        # Assign any remaining items to "unassigned"
        for item in work_items:
            if item.title not in assigned_items:
                assignments.append(Assignment(
                    agent="unassigned",
                    work_item=item,
                    priority=self._work_item_priority(item),
                    status=AssignmentStatus.PENDING,
                ))

        assignments.sort(key=lambda a: a.priority)
        return assignments

    # -- dependency checking ------------------------------------------------

    def check_dependencies(
        self, assignments: list[Assignment]
    ) -> list[dict[str, Any]]:
        """
        Identify blocking dependencies among assignments.

        Returns a list of dicts with keys:
        ``assignment``, ``blocked_by``, ``reason``.
        """
        assigned_titles = {
            a.work_item.title: a.agent for a in assignments
            if a.agent != "unassigned"
        }
        blockers: list[dict[str, Any]] = []
        for assignment in assignments:
            for dep_title in assignment.work_item.dependencies:
                if dep_title not in assigned_titles:
                    blockers.append({
                        "assignment": assignment.work_item.title,
                        "blocked_by": dep_title,
                        "reason": f"Dependency '{dep_title}' is not assigned to any agent.",
                    })
                    assignment.status = AssignmentStatus.BLOCKED
        return blockers

    # -- timeline estimation ------------------------------------------------

    def estimate_completion(
        self, assignments: list[Assignment]
    ) -> TimelineEstimate:
        """
        Estimate how long it will take to complete all assigned work.

        Assumes parallel execution across ``team_size`` agents.
        """
        active = [a for a in assignments if a.agent != "unassigned"]
        total_hours = sum(a.work_item.effort_hours for a in active)
        total_items = len(active)
        blocked = sum(
            1 for a in active if a.status == AssignmentStatus.BLOCKED
        )

        effective_team = max(1, self.team_size - blocked)
        days_parallel = total_hours / (effective_team * 8)  # 8h/day
        days_sequential = total_hours / 8

        return TimelineEstimate(
            total_items=total_items,
            total_effort_hours=total_hours,
            estimated_days_parallel=round(days_parallel, 1),
            estimated_days_sequential=round(days_sequential, 1),
            blockers=blocked,
        )

    # -- fleet report -------------------------------------------------------

    def generate_fleet_report(
        self,
        gaps: list[Gap],
        assignments: list[Assignment],
    ) -> str:
        """
        Produce a markdown summary of gaps and assignments.

        This is a lightweight report; for the full ecosystem report
        use ``fleet_report_generator.generate_ecosystem_report()``.
        """
        from .fleet_report_generator import generate_ecosystem_report
        return generate_ecosystem_report(
            snapshot=None,  # type: ignore[arg-type]
            gaps=gaps,
            assignments=assignments,
        )

    # -- private helpers ----------------------------------------------------

    @staticmethod
    def _gap_to_title(gap: Gap) -> str:
        """Generate a human-readable work title from a gap."""
        repo = gap.repo
        gt = gap.type.value.replace("_", " ").title()
        return f"[{repo}] {gt}: {gap.description[:60]}"

    @staticmethod
    def _infer_skills(gap: Gap) -> list[str]:
        """Infer required skills from gap metadata."""
        skills: list[str] = []
        if gap.type == GapType.MISSING_IMPLEMENTATION:
            skills.extend(["design", "python", "architecture"])
        elif gap.type == GapType.STALE_DATA:
            skills.extend(["documentation", "devops"])
        elif gap.type == GapType.MISSING_TESTS:
            skills.extend(["testing", "python"])
        elif gap.type == GapType.SPEC_CODE_MISMATCH:
            skills.extend(["design", "python", "architecture"])
        elif gap.type == GapType.ORPHANED_REPO:
            skills.extend(["documentation", "devops"])
        elif gap.type == GapType.UNRESOLVED_ISSUE:
            skills.extend(["documentation"])
        return list(dict.fromkeys(skills))  # deduplicate preserving order

    @staticmethod
    def _infer_dependencies(gap: Gap) -> list[str]:
        """Infer work dependencies from gap type."""
        deps: list[str] = []
        if gap.type == GapType.SPEC_CODE_MISMATCH:
            # Spec work should happen first
            deps.append("[flux-spec] spec review and approval")
        if gap.type == GapType.MISSING_TESTS:
            # Code should be implemented first
            deps.append(f"[{gap.repo}] implementation completion")
        return deps

    @staticmethod
    def _work_item_priority(item: WorkItem) -> float:
        """
        Numeric priority (lower = more urgent).

        Uses the canonical ``calculate_priority_score`` from GapAnalyzer,
        negated so that ascending sort puts highest-urgency first.
        This ensures Gap analysis and Work coordination agree on ordering.
        """
        sev = item.gap_severity if item.gap_severity else Severity.MEDIUM
        return -calculate_priority_score(sev, item.estimated_effort)
