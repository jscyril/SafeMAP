#!/usr/bin/env python3
"""Measure how strong the per-unit differential harness is.

For every accepted unit of a completed run, apply single
first-order mutation operators to the accepted Rust function, keep mutants
that still compile, and re-run the unit's differential test. A mutant is
"killed" if the harness rejects it. Surviving mutants are listed for manual
inspection: some may be semantically equivalent to the original.

Usage: scripts/harness_mutation_check.py RUN_DIR [--cases N] [--max-mutants K]
A whole-library run (draft_repair, llm_only) also needs --config, the run's
configuration: its units are the public functions of the planned interfaces.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
import tempfile
from itertools import zip_longest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from safemap.analysis.dependency_graph import create_translation_units  # noqa: E402
from safemap.config import load_config  # noqa: E402
from safemap.models import CAnalysis, MigrationPlan, ProjectInfo, from_dict  # noqa: E402
from safemap.pipeline import _direct_contract  # noqa: E402
from safemap.process import run_command  # noqa: E402
from safemap.translation.signature_generator import rust_identifier  # noqa: E402
from safemap.validation.clippy_runner import function_spans  # noqa: E402
from safemap.validation.llm_inputs import load as load_extra_inputs  # noqa: E402
from safemap.validation.members import expand_members, member_ids, merge_all  # noqa: E402
from safemap.validation.unit_harness import validate_units  # noqa: E402

OPERATORS = (
    ("relational", r"(?<=\s)==(?=\s)", "!="),
    ("relational", r"(?<=\s)!=(?=\s)", "=="),
    ("relational", r"(?<=\s)<=(?=\s)", "<"),
    ("relational", r"(?<=\s)>=(?=\s)", ">"),
    ("relational", r"(?<=\s)<(?=\s)", "<="),
    ("relational", r"(?<=\s)>(?=\s)", ">="),
    ("arithmetic", r"(?<=\s)\+(?=\s)", "-"),
    ("arithmetic", r"(?<=\s)-(?=\s)", "+"),
    ("logical", r"&&", "||"),
    ("logical", r"\|\|", "&&"),
    ("boolean", r"\btrue\b", "false"),
    ("boolean", r"\bfalse\b", "true"),
    ("literal", r"(?<![\w.])(\d+)(?![\w.])", None),
)


def mutants(function: str, limit: int) -> list[tuple[str, str]]:
    head, brace, body = function.partition("{")
    found = []
    for kind, pattern, replacement in OPERATORS:
        for match in re.finditer(pattern, body):
            if "//" in body[body.rfind("\n", 0, match.start()) + 1:match.start()]:
                continue  # in a comment: no change
            new = str(int(match.group(1)) + 1) if replacement is None else replacement
            mutated = body[:match.start()] + new + body[match.end():]
            found.append((f"{kind}:{match.group(0)}->{new}@{match.start()}", head + brace + mutated))
    # Spread the budget across operators rather than taking the first K.
    found.sort(key=lambda item: (hashlib.sha256(item[0].encode()).hexdigest(), item[0]))
    return found[:limit]


def public_functions(lib: str) -> dict[str, str]:
    """Source of each top-level public function."""
    lines = lib.splitlines(keepends=True)
    return {
        name: "".join(lines[first - 1:last]) for name, first, last in function_spans(lib)
        if any(line.startswith("pub fn") for line in lines[first - 1:last])
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("--cases", type=int, default=300)
    parser.add_argument("--max-mutants", type=int, default=8)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--random-only", action="store_true", help="disable coverage-guided inputs (baseline)")
    parser.add_argument("--extra-inputs", type=Path, help="frozen LLM-written inputs (scripts/generate_llm_inputs.py)")
    parser.add_argument("--config", type=Path, help="configuration of a whole-library run")
    args = parser.parse_args()
    run = args.run_dir.resolve()
    project = from_dict(ProjectInfo, json.loads((run / "project.json").read_text()))
    analysis = from_dict(CAnalysis, json.loads((run / "analysis/c_analysis.json").read_text()))
    plans = [from_dict(MigrationPlan, json.loads(path.read_text())) for path in sorted((run / "plans").glob("*.json"))]
    metrics = json.loads((run / "reports/metrics.json").read_text())
    accepted = metrics.get("fully_safe_accepted_unit_ids", [])
    crate = run / "final" / "rust"
    if args.config:
        plans = _direct_contract(analysis, create_translation_units(analysis), load_config(args.config))
        crate = run / "validation" / "direct_lib"  # the library that was scored
    c_file = Path(project.c_files[0])
    if not c_file.exists() and "external_corpus/" in str(c_file):
        # The run's checkout is gone; the repository keeps the same (hashed) sources.
        c_file = REPO_ROOT / "external_corpus" / str(c_file).split("external_corpus/", 1)[1]
    lib = (crate / "src" / "lib.rs").read_text(encoding="utf-8")
    extra = load_extra_inputs(args.extra_inputs)
    report = {"run": str(run), "cases": args.cases, "guided": not args.random_only,
              "extra_inputs": str(args.extra_inputs) if args.extra_inputs else None, "units": []}
    public = public_functions(lib) if args.config else {}
    by_id = {plan.unit_id: plan for plan in plans}
    for unit_id in accepted:
        if args.config:
            plan = by_id[unit_id]
            names = [m.function for m in plan.members if m.status == "planned"] or [plan.function]
            sources = [public[rust_identifier(name).removeprefix("r#")] for name in names]
            function = plan.function
        else:
            outcome = json.loads((run / "synthesis" / f"{unit_id}.json").read_text())
            sources, function = [outcome["rust_code"]], outcome["function"]
        entry = {"unit_id": unit_id, "function": function, "mutants": []}
        # A group shares its budget: its members' mutants, in turn.
        turns = zip_longest(*[mutants(source, args.max_mutants) for source in sources])
        chosen = [(source, *item) for turn in turns for source, item in zip(sources, turn) if item]
        for original, label, code in chosen[:args.max_mutants]:
            with tempfile.TemporaryDirectory(prefix="safemap-mutant-") as temp:
                copy = Path(temp) / "crate"
                shutil.copytree(crate, copy, ignore=shutil.ignore_patterns("target"))
                (copy / "src" / "lib.rs").write_text(lib.replace(original, code), encoding="utf-8")
                check = run_command(["cargo", "check", "--quiet"], copy, timeout=300)
                if check.status != "passed":
                    entry["mutants"].append({"mutant": label, "result": "stillborn"})
                    continue
                result = merge_all(plans, validate_units(
                    c_file, copy, Path(temp) / "work",
                    analysis.functions, expand_members(plans), analysis.structs, member_ids(plans, [unit_id]),
                    cases=args.cases, seed=1, guided=not args.random_only, extra_inputs=extra,
                    include_dirs=project.include_dirs,
                ))[unit_id]
                # Only an observed output mismatch is a kill; a harness or
                # oracle problem says nothing about the harness's strength.
                verdict = {"passed": "survived", "failed": "killed"}.get(result.status, "invalid")
                entry["mutants"].append({
                    "mutant": label, "result": verdict, "status": result.status,
                })
        live = [item for item in entry["mutants"] if item["result"] in {"killed", "survived"}]
        entry["killed"] = sum(item["result"] == "killed" for item in live)
        entry["compiled_mutants"] = len(live)
        report["units"].append(entry)
        print(f"{entry['function']:28} killed {entry['killed']}/{entry['compiled_mutants']}", flush=True)
    killed = sum(item["killed"] for item in report["units"])
    total = sum(item["compiled_mutants"] for item in report["units"])
    report["killed"], report["compiled_mutants"] = killed, total
    report["mutation_score"] = killed / total if total else None
    print(f"TOTAL killed {killed}/{total}")
    if args.output:
        args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
