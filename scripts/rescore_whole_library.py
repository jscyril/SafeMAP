#!/usr/bin/env python3
"""Score the crate of a finished whole-library run again under a configuration.

No model is called and the run is not changed. Prints one JSON line: the units
accepted then and now. Usage: rescore_whole_library.py RUN_DIR --config FILE
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from safemap.analysis.dependency_graph import create_translation_units  # noqa: E402
from safemap.analysis.rust_analyzer import analyze_rust_path  # noqa: E402
from safemap.config import load_config  # noqa: E402
from safemap.models import CAnalysis, ProjectInfo, from_dict  # noqa: E402
from safemap.pipeline import _direct_contract, _score_direct_crate  # noqa: E402
from safemap.validation.llm_inputs import load as load_extra_inputs  # noqa: E402
from safemap.validation.validator import validate_project  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    run, config = args.run_dir.resolve(), load_config(args.config)
    project = from_dict(ProjectInfo, json.loads((run / "project.json").read_text()))
    analysis = from_dict(CAnalysis, json.loads((run / "analysis/c_analysis.json").read_text()))
    before = json.loads((run / "reports/metrics.json").read_text())["fully_safe_accepted_unit_ids"]
    units = create_translation_units(analysis)
    with tempfile.TemporaryDirectory(prefix="safemap-rescore-") as temp:
        root = Path(temp) / "rust"
        shutil.copytree(run / "final" / "rust", root, ignore=shutil.ignore_patterns("target"))
        _, refused, _, behaviors = _score_direct_crate(
            project, analysis, units, _direct_contract(analysis, units, config), config,
            validate_project(root, config.validation), analyze_rust_path(root), root, Path(temp) / "work",
            seed=config.validation.seed, extra_inputs=load_extra_inputs(config.validation.extra_inputs),
        )
    after = [unit for unit, behavior in behaviors.items() if behavior.status == "passed"]
    print(json.dumps({
        "project": project.project_name, "run": str(run), "before": len(before), "after": len(after),
        "gained": sorted(set(after) - set(before)), "lost": sorted(set(before) - set(after)), "refused": refused,
    }))


if __name__ == "__main__":
    main()
