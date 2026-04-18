"""
CLI entry point for flux-meta-orchestrator.

Usage:
    python -m src scan          --token GITHUB_TOKEN [--org ORG]
    python -m src analyze        --token GITHUB_TOKEN [--org ORG]
    python -m src coordinate     --token GITHUB_TOKEN [--org ORG] [--team-size N]
    python -m src report         --token GITHUB_TOKEN [--org ORG] [--output FILE]
"""

from __future__ import annotations

import argparse
import json
import sys


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="flux-meta-orchestrator",
        description="Fleet-wide orchestration agent for the SuperInstance organisation.",
    )
    parser.add_argument(
        "--token", required=True,
        help="GitHub personal-access token (needs 'repo' scope).",
    )
    parser.add_argument(
        "--org", default="SuperInstance",
        help="GitHub organisation or user name. Default: SuperInstance.",
    )
    parser.add_argument(
        "--json", action="store_true",
        help="Output machine-readable JSON instead of human-readable text.",
    )
    parser.add_argument(
        "--team-size", type=int, default=4,
        help="Number of parallel agents (for 'coordinate'). Default: 4.",
    )
    parser.add_argument(
        "--output", "-o",
        help="Write report to FILE instead of stdout.",
    )
    parser.add_argument(
        "command", choices=["scan", "analyze", "coordinate", "report"],
        help="Orchestration command to run.",
    )
    return parser


def cmd_scan(token: str, org: str, json_mode: bool) -> None:
    """Scan the fleet and print repo summaries."""
    from .fleet_scanner import FleetScanner

    scanner = FleetScanner(token=token, org=org)
    snapshot = scanner.build_fleet_snapshot()

    if json_mode:
        data = {
            "org": snapshot.org,
            "scanned_at": snapshot.scanned_at,
            "repo_count": len(snapshot.repos),
            "repos": [
                {
                    "name": r.info.name,
                    "language": r.info.language,
                    "has_tests": r.has_tests,
                    "has_source_code": r.has_source_code,
                    "open_issues": len(r.issues),
                    "days_since_push": r.days_since_push,
                    "bottles": len(r.bottles),
                }
                for r in snapshot.repos
            ],
            "raw_errors": snapshot.raw_errors,
        }
        print(json.dumps(data, indent=2))
    else:
        print(f"Fleet scan: {snapshot.org}")
        print(f"Repos: {len(snapshot.repos)} | Scanned: {snapshot.scanned_at}")
        print()
        for r in snapshot.repos:
            test_ind = "✅" if r.has_tests else "❌"
            code_ind = "✅" if r.has_source_code else "❌"
            days = r.days_since_push
            days_str = f"{days}d" if days is not None else "N/A"
            print(f"  {r.info.name:30s} {r.info.language or 'N/A':10s} "
                  f"code:{code_ind} tests:{test_ind} "
                  f"issues:{len(r.issues):3d} push:{days_str:>5s} "
                  f"bottles:{len(r.bottles)}")
        if snapshot.raw_errors:
            print(f"\n⚠ {len(snapshot.raw_errors)} API error(s):")
            for err in snapshot.raw_errors:
                print(f"  - {err}")


def cmd_analyze(token: str, org: str, json_mode: bool) -> None:
    """Scan + gap analysis."""
    from .fleet_scanner import FleetScanner
    from .gap_analyzer import GapAnalyzer

    scanner = FleetScanner(token=token, org=org)
    snapshot = scanner.build_fleet_snapshot()

    analyzer = GapAnalyzer()
    gaps = analyzer.analyze(snapshot)

    if json_mode:
        data = {
            "org": snapshot.org,
            "gap_count": len(gaps),
            "gaps": [
                {
                    "type": g.type.value,
                    "severity": g.severity.value,
                    "repo": g.repo,
                    "description": g.description,
                    "action": g.suggested_action,
                    "effort": g.effort_estimate,
                    "priority_score": g.priority_score,
                }
                for g in gaps
            ],
        }
        print(json.dumps(data, indent=2))
    else:
        print(f"Gap analysis: {snapshot.org} — {len(gaps)} gap(s) found\n")
        for i, g in enumerate(gaps, 1):
            sev_icon = {
                "critical": "🔴", "high": "🟠", "medium": "🟡", "low": "🟢",
            }.get(g.severity.value, "⚪")
            print(f"  {i:3d}. {sev_icon} [{g.severity.value:8s}] {g.repo:20s} — {g.description}")
            print(f"       Effort: {g.effort_estimate:6s} | Action: {g.suggested_action}")


def cmd_coordinate(token: str, org: str, team_size: int, json_mode: bool) -> None:
    """Scan + analyze + coordinate work."""
    from .fleet_scanner import FleetScanner
    from .gap_analyzer import GapAnalyzer
    from .work_coordinator import WorkCoordinator

    scanner = FleetScanner(token=token, org=org)
    snapshot = scanner.build_fleet_snapshot()

    analyzer = GapAnalyzer()
    gaps = analyzer.analyze(snapshot)

    coord = WorkCoordinator(team_size=team_size)
    work_items = coord.generate_work_queue(gaps)

    # Simple skill-based matching
    agent_skills = {
        f"agent-{i}": ["python", "testing", "design", "documentation"]
        for i in range(team_size)
    }
    assignments = coord.match_agent_to_work(agent_skills, work_items)
    blockers = coord.check_dependencies(assignments)
    timeline = coord.estimate_completion(assignments)

    if json_mode:
        data = {
            "work_items": len(work_items),
            "assignments": [
                {
                    "agent": a.agent,
                    "title": a.work_item.title,
                    "repo": a.work_item.repo,
                    "priority": a.priority,
                    "status": a.status,
                }
                for a in assignments
            ],
            "blockers": blockers,
            "timeline": {
                "items": timeline.total_items,
                "effort_hours": timeline.total_effort_hours,
                "days_parallel": timeline.estimated_days_parallel,
                "days_sequential": timeline.estimated_days_sequential,
                "blocked": timeline.blockers,
            },
        }
        print(json.dumps(data, indent=2))
    else:
        print(f"Work coordination: {snapshot.org}")
        print(f"Items: {len(work_items)} | Team: {team_size} | Blockers: {len(blockers)}")
        print(f"Timeline: ~{timeline.estimated_days_parallel}d parallel, "
              f"~{timeline.estimated_days_sequential}d sequential")
        print()
        for a in assignments:
            status_icon = {
                "pending": "⬜", "in_progress": "🔵",
                "blocked": "🚫", "completed": "✅",
            }.get(a.status, "⬜")
            print(f"  {status_icon} [{a.agent:12s}] P{a.priority} {a.work_item.title}")
        if blockers:
            print(f"\n⚠ {len(blockers)} blocker(s):")
            for b in blockers:
                print(f"  - {b['assignment']} blocked by {b['blocked_by']}")


def cmd_report(token: str, org: str, output: str | None, json_mode: bool) -> None:
    """Full scan + analyze + coordinate + generate markdown report."""
    from .fleet_scanner import FleetScanner
    from .gap_analyzer import GapAnalyzer
    from .work_coordinator import WorkCoordinator
    from .fleet_report_generator import generate_ecosystem_report

    scanner = FleetScanner(token=token, org=org)
    snapshot = scanner.build_fleet_snapshot()

    analyzer = GapAnalyzer()
    gaps = analyzer.analyze(snapshot)

    coord = WorkCoordinator()
    work_items = coord.generate_work_queue(gaps)
    agent_skills = {
        f"agent-{i}": ["python", "testing", "design"]
        for i in range(coord.team_size)
    }
    assignments = coord.match_agent_to_work(agent_skills, work_items)

    report = generate_ecosystem_report(snapshot, gaps, assignments)

    if output:
        with open(output, "w") as f:
            f.write(report)
        print(f"Report written to {output}")
    else:
        print(report)


def main(argv: list[str] | None = None) -> None:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "scan":
            cmd_scan(args.token, args.org, args.json)
        elif args.command == "analyze":
            cmd_analyze(args.token, args.org, args.json)
        elif args.command == "coordinate":
            cmd_coordinate(args.token, args.org, args.team_size, args.json)
        elif args.command == "report":
            cmd_report(args.token, args.org, args.output, args.json)
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        sys.exit(130)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
