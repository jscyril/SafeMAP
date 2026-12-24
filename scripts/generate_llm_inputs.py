#!/usr/bin/env python3
"""Freeze LLM-written inputs for the weakly covered functions of a corpus.

Run once per corpus, before any translation, and point
`validation.extra_inputs` at the output. Only the C front end runs (no
translation): the model sees each C function and its harness input format,
never a Rust translation, and the inputs are kept only if they reach a
SanitizerCoverage edge the random and coverage-guided inputs missed.

Usage: scripts/generate_llm_inputs.py CONFIG OUTPUT_JSON [CORPUS_DIR]
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from safemap.analysis.c_analyzer import analyze_c_project  # noqa: E402
from safemap.analysis.dependency_graph import create_translation_units  # noqa: E402
from safemap.artifacts import ArtifactStore  # noqa: E402
from safemap.config import load_config  # noqa: E402
from safemap.cli import load_dotenv  # noqa: E402
from safemap.ingestion.file_discovery import corpus_projects  # noqa: E402
from safemap.ingestion.project_loader import ingest_project  # noqa: E402
from safemap.llm.client import build_client  # noqa: E402
from safemap.pipeline import _effective_analysis  # noqa: E402
from safemap.translation.migration_planner import create_migration_plans  # noqa: E402
from safemap.validation import llm_inputs  # noqa: E402
from safemap.validation.coverage_guided import guide  # noqa: E402
from safemap.validation.unit_harness import WEAK_COVERAGE, build_specs  # noqa: E402


def main() -> None:
    if len(sys.argv) not in (3, 4):
        sys.exit(__doc__)
    load_dotenv(REPO_ROOT / ".env")
    config = load_config(sys.argv[1])
    output = Path(sys.argv[2])
    corpus = Path(sys.argv[3] if len(sys.argv) == 4 else config.project.input)
    client = build_client(config.llm)
    seed, cases = config.validation.seed, config.validation.differential_test_inputs
    frozen = llm_inputs.load(output) if output.exists() else {}  # resume
    projects = corpus_projects(corpus)
    for source in projects:
        entries = {}
        with tempfile.TemporaryDirectory(prefix="safemap-llm-inputs-") as temp:
            store = ArtifactStore.create(Path(temp), source.name)
            project = ingest_project(source.resolve(), store)
            if len(project.c_files) != 1:
                print(f"{source.name}: skipped ({len(project.c_files)} C files)", flush=True)
                continue
            c_file = Path(project.c_files[0])
            analysis = _effective_analysis(analyze_c_project(project), config)
            units = create_translation_units(analysis)
            plans = create_migration_plans(
                analysis, units, config.translation.automatic_confidence_threshold,
                use_safe_signatures=config.translation.use_safe_signatures,
                use_idiom_plans=config.translation.use_idiom_plans,
            )
            planned = [p.unit_id for p in plans if p.status == "planned"]
            specs, _ = build_specs(c_file, analysis.functions, plans, analysis.structs, planned,
                                   cases=cases, seed=seed)
            specs = [s for s in specs if llm_inputs.input_key(c_file, s.function.name) not in frozen]
            if not specs:
                continue
            guide(specs, c_file, Path(temp) / "coverage", project.include_dirs, seed)
            entries = llm_inputs.generate(specs, client, c_file, Path(temp) / "llm", project.include_dirs, seed,
                                          threshold=WEAK_COVERAGE)
        for entry in entries.values():
            print(f"{source.name:16} {entry['function']:28} edges "
                  f"{entry['edges_before']}->{entry['edges_after']}/{entry['edges']} "
                  f"+{len(entry['inputs'])} inputs", flush=True)
        frozen.update(entries)
        output.write_text(json.dumps(frozen, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"{len(frozen)} weakly covered functions, "
          f"{sum(len(e['inputs']) for e in frozen.values())} inputs -> {output}")


if __name__ == "__main__":
    main()
