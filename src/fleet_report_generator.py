"""
Fleet Report Generator — produces comprehensive fleet state reports.

Generates a markdown document suitable for committing to a fleet-visible
location (e.g. the fleet-map repo or a status page).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

# Import sibling modules
from .fleet_scanner import FleetSnapshot, RepoSnapshot
from .gap_analyzer import Gap, GapType, Severity
from .work_coordinator import Assignment, AssignmentStatus, TimelineEstimate


# ---------------------------------------------------------------------------
# Section generators
# ---------------------------------------------------------------------------

def _section(title: str) -> str:
    return f"\n## {title}\n"


def _sub(title: str) -> str:
    return f"\n### {title}\n"


def generate_ecosystem_report(
    snapshot: Optional[FleetSnapshot],
    gaps: list[Gap],
    assignments: Optional[list[Assignment]] = None,
) -> str:
    """
    Generate a comprehensive fleet ecosystem report as markdown.

    Parameters
    ----------
    snapshot : FleetSnapshot or None
        Full fleet state. If None, the report focuses on gaps/assignments.
    gaps : list[Gap]
        Identified gaps (should be pre-sorted by priority).
    assignments : list[Assignment] or None
        Agent assignments. If None, the work-queue section is skipped.
    """
    lines: list[str] = []
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines.append(f"# 🌊 Flux Ecosystem Fleet Report")
    lines.append(f"\n**Generated:** {now}")
    lines.append(f"**Orchestrator:** flux-meta-orchestrator v1.0")

    # -- Fleet Overview -----------------------------------------------------
    lines.append(_section("Fleet Overview"))
    if snapshot:
        lines.append(f"- **Organisation:** {snapshot.org}")
        lines.append(f"- **Repos scanned:** {len(snapshot.repos)}")
        lines.append(f"- **Total open issues:** {snapshot.total_open_issues}")
        lines.append(f"- **Scanned at:** {snapshot.scanned_at}")
    else:
        lines.append("> No fleet snapshot available.")
    lines.append(f"- **Gaps identified:** {len(gaps)}")

    # -- Severity breakdown -------------------------------------------------
    lines.append(_section("Gap Severity Breakdown"))
    sev_counts: dict[str, int] = {}
    for g in gaps:
        sev_counts[g.severity.value] = sev_counts.get(g.severity.value, 0) + 1
    if sev_counts:
        for sev in ("critical", "high", "medium", "low"):
            cnt = sev_counts.get(sev, 0)
            indicator = {"critical": "🔴", "high": "🟠", "medium": "🟡", "low": "🟢"}.get(sev, "⚪")
            lines.append(f"- {indicator} **{sev.upper()}:** {cnt}")
    else:
        lines.append("No gaps identified — fleet is healthy! 🎉")

    # -- Repo Health Matrix -------------------------------------------------
    lines.append(_section("Repo Health Matrix"))
    if snapshot:
        lines.append("| Repo | Language | Tests | Issues | Last Push | Status |")
        lines.append("|------|----------|-------|--------|-----------|--------|")
        for repo in snapshot.repos:
            days = repo.days_since_push
            days_str = f"{days}d ago" if days is not None else "N/A"
            test_ind = "✅" if repo.has_tests else "❌"
            issue_count = len(repo.issues)
            # Determine status
            if days is not None and days > 60:
                status = "🔴 Orphaned"
            elif days is not None and days > 30:
                status = "🟠 Stale"
            elif issue_count > 10:
                status = "🟠 Backlog"
            elif not repo.has_source_code:
                status = "🟡 Spec-only"
            elif repo.has_tests:
                status = "🟢 Healthy"
            else:
                status = "🟡 No Tests"
            lines.append(
                f"| {repo.info.name} | {repo.info.language or 'N/A'} "
                f"| {test_ind} | {issue_count} | {days_str} | {status} |"
            )
    else:
        lines.append("> No snapshot data.")

    # -- Open Issues --------------------------------------------------------
    lines.append(_section("Open Issues (across fleet)"))
    if snapshot:
        all_issues = [
            (repo.info.name, issue)
            for repo in snapshot.repos
            for issue in repo.issues
        ]
        if all_issues:
            for repo_name, issue in all_issues[:50]:  # cap at 50
                labels = ", ".join(issue.labels) if issue.labels else ""
                lines.append(
                    f"- **{repo_name}** #{issue.number}: {issue.title}"
                    + (f" _[{labels}]_" if labels else "")
                )
            if len(all_issues) > 50:
                lines.append(f"\n> ... and {len(all_issues) - 50} more issues.")
        else:
            lines.append("No open issues across the fleet.")
    else:
        lines.append("> No snapshot data.")

    # -- Gap Analysis -------------------------------------------------------
    lines.append(_section("Gap Analysis"))
    if gaps:
        for i, gap in enumerate(gaps, 1):
            sev_emoji = {
                Severity.CRITICAL: "🔴",
                Severity.HIGH: "🟠",
                Severity.MEDIUM: "🟡",
                Severity.LOW: "🟢",
            }.get(gap.severity, "⚪")
            lines.append(f"#### {i}. {sev_emoji} [{gap.type.value}] {gap.repo}")
            lines.append(f"\n{gap.description}")
            lines.append(f"\n**Action:** {gap.suggested_action}")
            lines.append(f"**Effort:** {gap.effort_estimate}  ")
            lines.append("")
    else:
        lines.append("No gaps detected.")

    # -- Work Queue / Assignments -------------------------------------------
    if assignments is not None:
        lines.append(_section("Work Queue & Assignments"))
        for asgn in assignments:
            wi = asgn.work_item
            status_icon = {
                AssignmentStatus.PENDING: "⬜",
                AssignmentStatus.IN_PROGRESS: "🔵",
                AssignmentStatus.BLOCKED: "🚫",
                AssignmentStatus.COMPLETED: "✅",
            }.get(asgn.status, "⬜")
            lines.append(
                f"#### {status_icon} [{asgn.agent}] P{asgn.priority}: {wi.title}"
            )
            lines.append(f"\n{wi.description}")
            lines.append(f"- **Repo:** {wi.repo}")
            lines.append(f"- **Effort:** {wi.estimated_effort} (~{wi.effort_hours}h)")
            lines.append(f"- **Skills:** {', '.join(wi.required_skills) or 'any'}")
            if wi.dependencies:
                lines.append(f"- **Depends on:** {', '.join(wi.dependencies)}")
            lines.append("")

    # -- Recommendations ----------------------------------------------------
    lines.append(_section("Recommendations"))
    recommendations = _build_recommendations(gaps, snapshot)
    for idx, rec in enumerate(recommendations, 1):
        lines.append(f"{idx}. {rec}")

    lines.append("")
    lines.append("---")
    lines.append("_Report generated by flux-meta-orchestrator_")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Recommendation builder
# ---------------------------------------------------------------------------

def _build_recommendations(
    gaps: list[Gap],
    snapshot: Optional[FleetSnapshot],
) -> list[str]:
    """Generate actionable recommendations from gap data."""
    recs: list[str] = []

    # Critical issues first
    critical = [g for g in gaps if g.severity == Severity.CRITICAL]
    if critical:
        recs.append(
            f"**URGENT:** Address {len(critical)} critical gaps. "
            "These represent missing implementations or severe spec-code mismatches."
        )

    # Test gaps
    test_gaps = [g for g in gaps if g.type == GapType.MISSING_TESTS]
    if test_gaps:
        repos = ", ".join(g.repo for g in test_gaps[:5])
        recs.append(
            f"Add tests to {len(test_gaps)} repos: {repos}"
            + ("..." if len(test_gaps) > 5 else "")
        )

    # Orphaned repos
    orphans = [g for g in gaps if g.type == GapType.ORPHANED_REPO]
    if orphans:
        recs.append(
            f"Review {len(orphans)} potentially orphaned repos for archival or maintenance."
        )

    # Stale data
    stale = [g for g in gaps if g.type == GapType.STALE_DATA]
    if stale:
        recs.append(
            f"Refresh stale fleet-map data in {len(stale)} repos to reflect current state."
        )

    # Issue backlogs
    issue_gaps = [g for g in gaps if g.type == GapType.UNRESOLVED_ISSUE]
    if issue_gaps:
        recs.append(
            f"Triage issue backlogs in {len(issue_gaps)} repos to reduce noise."
        )

    if not recs:
        recs.append("Fleet is in good shape! Continue monitoring and maintaining current standards.")

    return recs
