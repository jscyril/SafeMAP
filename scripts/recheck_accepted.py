#!/usr/bin/env python3
"""Re-validate a finished run's accepted units with the current harness.

Usage: scripts/recheck_accepted.py OUT_JSON RUN_DIR... [--seed N]
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from safemap.models import CAnalysis, MigrationPlan, ProjectInfo, from_dict  # noqa: E402
from safemap.validation.unit_harness import validate_units  # noqa: E402


def main() -> None:
    args = sys.argv[1:]
    seed = int(args[args.index("--seed") + 1]) if "--seed" in args else 20260728
    args = [a for i, a in enumerate(args) if a != "--seed" and (i == 0 or args[i - 1] != "--seed")]
    out, runs = Path(args[0]), [Path(a).resolve() for a in args[1:]]
    report = []
    for run in runs:
        project = from_dict(ProjectInfo, json.loads((run / "project.json").read_text()))
        analysis = from_dict(CAnalysis, json.loads((run / "analysis/c_analysis.json").read_text()))
        plans = [from_dict(MigrationPlan, json.loads(p.read_text())) for p in sorted((run / "plans").glob("*.json"))]
        accepted = json.loads((run / "reports/metrics.json").read_text()).get("fully_safe_accepted_unit_ids", [])
        c_file = Path(project.c_files[0])
        if not c_file.exists() and "external_corpus/" in str(c_file):
            c_file = REPO_ROOT / "external_corpus" / str(c_file).split("external_corpus/", 1)[1]
        if not accepted:
            continue
        results = validate_units(c_file, run / "final/rust", out.parent / "work" / run.name,
                                 analysis.functions, plans, analysis.structs, accepted, cases=1000, seed=seed)
        for unit_id in accepted:
            r = results[unit_id]
            report.append({"run": run.name, "project": project.project_name, "unit_id": unit_id,
                           "function": r.function, "status": r.status, "reason": r.reason,
                           "edges": r.edges, "random_edges_covered": r.random_edges_covered,
                           "edges_covered": r.edges_covered, "guided_cases": r.guided_cases,
                           "weakly_validated": r.weakly_validated, "first_mismatch": r.first_mismatch})
            print(f"{project.project_name:14} {r.function:28} {r.status:12} "
                  f"edges {r.random_edges_covered}->{r.edges_covered}/{r.edges}"
                  f"{'  WEAK' if r.weakly_validated else ''}", flush=True)
    out.write_text(json.dumps(report, indent=1) + "\n")
    still = sum(r["status"] == "passed" for r in report)
    print(f"still accepted {still}/{len(report)}; weakly validated {sum(r['weakly_validated'] for r in report)}")


if __name__ == "__main__":
    main()
