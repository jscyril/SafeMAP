from __future__ import annotations

import json
import copy
import os
import re
import hashlib
import shutil
import time
from pathlib import Path

from .analysis.c_analyzer import analyze_c_project
from .analysis.dependency_graph import (
    create_independent_translation_units,
    create_translation_units,
)
from .analysis.eligibility import classify_analysis
from .analysis.rust_analyzer import analyze_rust_path
from .artifacts import ArtifactStore
from .config import LLMConfig, SafeMapConfig
from .ingestion.project_loader import ingest_project
from .llm.client import LLMClient, ProviderUnavailable, build_client
from .metrics.report_generator import comparison_csv, generate_markdown
from .metrics.residual_unsafe import classify_residual_unsafe
from .models import (
    CAnalysis, MigrationPlan, PatternMigration, ProjectInfo, RunMetrics, TranslationUnit,
    from_dict,
)
from .process import run_command
from .translation.c2rust_runner import run_c2rust
from .translation.draft_repair import DraftScore, draft_and_repair
from .translation.signature_generator import call_interface, crate_name, rust_identifier
from .translation.migration_planner import create_migration_plans
from .translation.rewriter import rewrite_function
from .translation.safe_synthesizer import synthesize_safe_crate
from .translation.unit_synthesis import feedback_for, render_struct_prelude, synthesize_units
from .validation.llm_inputs import load as load_extra_inputs
from .validation.members import expand_members, member_ids, merge_all
from .validation.unit_harness import validate_units
from .repair.compiler_repair import repair_function
from .repair.error_parser import parse_cargo_diagnostics
from .validation.validator import validate_project
from .validation.clippy_runner import clippy_error_lines, function_spans
from .validation.differential_tester import (
    build_and_compare_projects,
    validate_c_oracle_sanitizers,
)
from .analysis.complexity_metrics import cyclomatic_complexity
from .llm.response_parser import reject_forbidden_constructs


def run_pipeline(
    input_path: str | Path,
    output_base: str | Path,
    config: SafeMapConfig,
    client: LLMClient | None = None,
) -> ArtifactStore:
    started = time.monotonic()
    source = Path(input_path).resolve()
    project_name = config.project.name or source.stem
    store = ArtifactStore.create(Path(output_base).resolve(), project_name)
    store.record_environment()
    _record_tool_versions(store)
    project = ingest_project(source, store)
    raw_analysis = analyze_c_project(project)
    store.write_json("analysis/c_analysis_raw.json", raw_analysis)
    analysis = _effective_analysis(raw_analysis, config)
    store.write_json("analysis/c_analysis.json", analysis)
    units = (
        create_translation_units(analysis)
        if config.translation.use_dependency_grouping
        else create_independent_translation_units(analysis)
    )
    store.write_json("analysis/translation_units.json", [item.to_dict() for item in units])
    eligibility = classify_analysis(analysis)
    store.write_json("analysis/eligibility.json", [item.to_dict() for item in eligibility])
    plans = (
        create_migration_plans(
            analysis,
            units,
            config.translation.automatic_confidence_threshold,
            use_safe_signatures=config.translation.use_safe_signatures,
            use_idiom_plans=config.translation.use_idiom_plans,
            use_handles=config.translation.handle_sequences,
            use_bundles=config.translation.unit_bundles,
        )
        if config.translation.use_static_guidance
        else _unguided_plans(units)
    )
    for plan in plans:
        store.write_json(f"plans/{plan.unit_id}.json", plan)
    store.write_json(
        "analysis/component_configuration.json",
        {
            "use_static_guidance": config.translation.use_static_guidance,
            "use_pointer_roles": config.translation.use_pointer_roles,
            "use_safe_signatures": config.translation.use_safe_signatures,
            "use_dependency_grouping": config.translation.use_dependency_grouping,
            "use_idiom_plans": config.translation.use_idiom_plans,
            "use_validation_feedback": config.translation.use_validation_feedback,
        },
    )
    baseline_result = run_c2rust(project, store) if config.translation.use_c2rust else None
    baseline_root = store.path("baseline/rust")
    final_root = store.path("final/rust")
    used_direct_translation = False
    direct_llm_usage: dict[str, int | str] | None = None
    baseline_metrics = analyze_rust_path(baseline_root) if list(baseline_root.rglob("*.rs")) else None
    if baseline_metrics:
        store.write_json("analysis/baseline_rust.json", baseline_metrics)
    if config.translation.engine == "unit":
        metrics = _unit_engine(
            project, analysis, units, plans, eligibility, store, config, client,
            baseline_metrics, final_root,
        )
    else:
        synthesized_units: list[str] = []
        synthesized_units = synthesize_safe_crate(
            project,
            analysis.functions,
            plans,
            final_root,
            structs=analysis.structs,
        )
        if synthesized_units:
            store.write_json("logs/safe_synthesis.json", {
                "status": "passed",
                "generated_units": synthesized_units,
            })
        if baseline_result and baseline_result.status == "passed" and config.translation.use_llm:
            if not (final_root / "Cargo.toml").exists():
                shutil.copytree(baseline_root, final_root, dirs_exist_ok=True)
        elif (
            not synthesized_units
            and config.translation.use_llm
            and _project_loc(project) <= config.translation.direct_llm_max_c_loc
        ):
            llm = client or build_client(config.llm)
            contract = _direct_contract(analysis, units, config)
            several = {} if config.translation.direct_calls == 1 else {
                "calls": config.translation.direct_calls,
                "repair": config.translation.direct_repair,
                "score": _draft_scorer(project, analysis, units, contract, store, config),
            }
            try:
                direct_llm_usage = _direct_llm_translation(
                    project,
                    final_root,
                    llm,
                    store,
                    config.llm,
                    contract,
                    analysis.structs,
                    **several,
                )
                used_direct_translation = True
            except ProviderUnavailable:
                raise  # an outage must stop the run, not score the baseline 0
            except Exception as error:
                store.write_json("logs/direct_llm_error.json", {
                    "status": "failed", "reason": str(error),
                })
                call_path = store.path("logs/direct_llm_call.json")
                if call_path.is_file():
                    call_record = json.loads(
                        call_path.read_text(encoding="utf-8")
                    )
                    call_record["status"] = (
                        "rejected"
                        if call_record.get("response_path")
                        else "failed"
                    )
                    call_record["failure"] = {
                        "type": type(error).__name__,
                        "message": str(error),
                    }
                    store.write_json("logs/direct_llm_call.json", call_record)
        metrics = RunMetrics(
            project=project.project_name,
            baseline=baseline_metrics,
            baseline_compile=_compile_status(store.path("baseline/compile.json")),
            total_units=len(units),
        )
        _apply_eligibility_metrics(metrics, eligibility)
        _apply_synthesis_metrics(metrics, plans, synthesized_units)
        _record_synthesized_idioms(metrics, plans, synthesized_units)
        if direct_llm_usage:
            metrics.llm_calls += int(direct_llm_usage.get("calls", 1))
            metrics.llm_input_tokens += int(direct_llm_usage.get("input_tokens", 0))
            metrics.llm_output_tokens += int(direct_llm_usage.get("output_tokens", 0))
        if (
            config.translation.use_llm
            and final_root.exists()
            and not used_direct_translation
            and not synthesized_units
        ):
            llm = client or build_client(config.llm)
            _rewrite_units(
                analysis, units, plans, final_root, llm, store, metrics,
                max_repair_attempts=(
                    config.translation.max_repair_attempts
                    if config.translation.use_validation_feedback
                    else 0
                ),
                guided=config.translation.use_static_guidance,
            )
        if final_root.exists() and (final_root / "Cargo.toml").exists():
            validation = validate_project(final_root, config.validation)
            if (
                config.validation.run_differential_tests
                and len(project.c_files) == 1
            ):
                # Direct translations are scored per unit, with the sanitized
                # unit harness (_direct_unit_acceptance); the project-level
                # sanitizer sweep would only repeat that work, slowly.
                if config.validation.run_c_sanitizers and not used_direct_translation:
                    validation.c_sanitizers = validate_c_oracle_sanitizers(
                        Path(project.c_files[0]),
                        seed=config.validation.seed,
                        random_inputs=config.validation.differential_test_inputs,
                        functions=analysis.functions,
                        plans=plans,
                        structs=analysis.structs,
                        artifact_path=store.path(
                            "validation/c_sanitizer_cases.json"
                        ),
                    )
                validation.differential = build_and_compare_projects(
                    Path(project.c_files[0]), final_root,
                    seed=config.validation.seed,
                    random_inputs=config.validation.differential_test_inputs,
                    functions=analysis.functions,
                    plans=plans,
                    structs=analysis.structs,
                    artifact_path=store.path(
                        "validation/differential_cases.json"
                    ),
                )
            store.write_json("validation/results.json", validation)
            metrics.safemap_compile = validation.compile.status == "passed"
            if validation.tests.passed is not None:
                total = validation.tests.passed + (validation.tests.failed or 0)
                metrics.test_pass_rate = validation.tests.passed / total if total else None
            metrics.safemap = analyze_rust_path(final_root)
            metrics.residual_unsafe = classify_residual_unsafe(final_root)
            if validation.differential.passed is not None:
                total = validation.differential.passed + (validation.differential.failed or 0)
                metrics.differential_pass_rate = (
                    validation.differential.passed / total if total else None
                )
            metrics.maintainability = _maintainability(final_root)
            store.write_json("analysis/final_rust.json", metrics.safemap)
            _apply_safe_acceptance(metrics, plans, validation, final_root)
            if used_direct_translation:
                _direct_unit_acceptance(
                    project, analysis, units, store, config, metrics,
                    validation, final_root,
                )
    _apply_research_metric_maps(metrics)
    _write_unit_decisions(
        store,
        project,
        analysis,
        units,
        eligibility,
        plans,
        metrics,
    )
    metrics.translation_seconds = time.monotonic() - started
    _write_reports(store, metrics)
    store.write_json("run_status.json", {
        "status": "completed",
        "baseline_status": baseline_result.status if baseline_result else "skipped",
        "final_project": str(final_root) if final_root.exists() else None,
    })
    return store


def _effective_analysis(
    analysis: CAnalysis,
    config: SafeMapConfig,
) -> CAnalysis:
    effective = copy.deepcopy(analysis)
    if not config.translation.use_pointer_roles:
        for function in effective.functions:
            function.pointer_facts = []
    return effective


def load_project(store: ArtifactStore) -> ProjectInfo:
    return from_dict(ProjectInfo, store.read_json("project.json"))


def analyze_c_stage(store: ArtifactStore) -> CAnalysis:
    analysis = analyze_c_project(load_project(store))
    store.write_json("analysis/c_analysis.json", analysis)
    units = create_translation_units(analysis)
    store.write_json("analysis/translation_units.json", [item.to_dict() for item in units])
    store.write_json(
        "analysis/eligibility.json",
        [item.to_dict() for item in classify_analysis(analysis)],
    )
    return analysis


def plan_stage(store: ArtifactStore, threshold: float = 0.75) -> list[MigrationPlan]:
    analysis = from_dict(CAnalysis, store.read_json("analysis/c_analysis.json"))
    units = [
        from_dict(TranslationUnit, item)
        for item in store.read_json("analysis/translation_units.json")
    ]
    plans = create_migration_plans(analysis, units, threshold)
    for plan in plans:
        store.write_json(f"plans/{plan.unit_id}.json", plan)
    return plans


def rewrite_stage(
    store: ArtifactStore,
    config: SafeMapConfig,
    client: LLMClient | None = None,
) -> RunMetrics:
    project = load_project(store)
    analysis = from_dict(CAnalysis, store.read_json("analysis/c_analysis.json"))
    units = [
        from_dict(TranslationUnit, item)
        for item in store.read_json("analysis/translation_units.json")
    ]
    plans = [
        from_dict(MigrationPlan, json.loads(path.read_text(encoding="utf-8")))
        for path in sorted(store.path("plans").glob("*.json"))
    ]
    baseline_root = store.path("baseline/rust")
    final_root = store.path("final/rust")
    if not final_root.exists():
        if not baseline_root.exists():
            raise FileNotFoundError("No baseline Rust project is available")
        shutil.copytree(baseline_root, final_root, dirs_exist_ok=True)
    metrics = RunMetrics(project=project.project_name)
    _rewrite_units(
        analysis, units, plans, final_root,
        client or build_client(config.llm), store, metrics,
        max_repair_attempts=config.translation.max_repair_attempts,
    )
    store.write_json("reports/rewrite_metrics.json", metrics)
    return metrics


def repair_stage(
    store: ArtifactStore,
    config: SafeMapConfig,
    client: LLMClient | None = None,
) -> list[dict]:
    analysis = from_dict(CAnalysis, store.read_json("analysis/c_analysis.json"))
    functions = {item.name: item for item in analysis.functions}
    final_root = store.path("final/rust")
    results = []
    llm = client or build_client(config.llm)
    for path in sorted(store.path("plans").glob("*.json")):
        plan = from_dict(MigrationPlan, json.loads(path.read_text(encoding="utf-8")))
        name = plan.target_signature.split("fn ", 1)[-1].split("(", 1)[0].strip()
        rust_file = _find_function_file(final_root, name)
        if rust_file is None or name not in functions:
            continue
        history = repair_function(
            functions[name], plan, rust_file, final_root, llm, store,
            config.translation.max_repair_attempts,
        )
        results.append(history.to_dict())
    return results


def report_stage(store: ArtifactStore) -> RunMetrics:
    project = load_project(store)
    baseline_root = store.path("baseline/rust")
    final_root = store.path("final/rust")
    metrics = RunMetrics(
        project=project.project_name,
        baseline=analyze_rust_path(baseline_root) if baseline_root.exists() else None,
        safemap=analyze_rust_path(final_root) if final_root.exists() else None,
        baseline_compile=_compile_status(store.path("baseline/compile.json")),
    )
    validation_path = store.path("validation/results.json")
    if validation_path.exists():
        validation = json.loads(validation_path.read_text(encoding="utf-8"))
        metrics.safemap_compile = validation["compile"]["status"] == "passed"
    if final_root.exists():
        metrics.residual_unsafe = classify_residual_unsafe(final_root)
    _write_reports(store, metrics)
    return metrics


def _rewrite_units(
    analysis: CAnalysis,
    units: list[TranslationUnit],
    plans: list[MigrationPlan],
    final_root: Path,
    client: LLMClient,
    store: ArtifactStore,
    metrics: RunMetrics,
    max_repair_attempts: int = 5,
    guided: bool = True,
) -> None:
    functions = {item.name: item for item in analysis.functions}
    plan_by_id = {item.unit_id: item for item in plans}
    for unit in units:
        plan = plan_by_id[unit.unit_id]
        if plan.status != "planned" or not plan.patterns:
            if plan.status != "planned":
                metrics.failed_units.append({
                    "unit_id": unit.unit_id,
                    "reason": plan.reason or "Manual review required",
                })
            continue
        rust_file = _find_function_file(final_root, unit.rust_function)
        if rust_file is None:
            metrics.failed_units.append({
                "unit_id": unit.unit_id,
                "reason": f"Rust function not found: {unit.rust_function}",
            })
            continue
        try:
            usage = rewrite_function(
                functions[unit.c_function], plan, rust_file, client, store,
                guided=guided,
            )
            metrics.llm_calls += 1
            metrics.llm_input_tokens += usage["input_tokens"]
            metrics.llm_output_tokens += usage["output_tokens"]
            for pattern in plan.patterns:
                metrics.migrated_idioms[pattern.pattern] = (
                    metrics.migrated_idioms.get(pattern.pattern, 0) + 1
                )
            if (final_root / "Cargo.toml").exists():
                history = repair_function(
                    functions[unit.c_function], plan, rust_file, final_root,
                    client, store, max_repair_attempts,
                )
                applied_repairs = sum(
                    attempt.response_status == "applied" for attempt in history.attempts
                )
                metrics.repair_attempts += applied_repairs
                metrics.llm_calls += applied_repairs
                if history.status != "passed":
                    metrics.failed_units.append({
                        "unit_id": unit.unit_id,
                        "reason": "Compiler repair budget exhausted; rewrite rolled back",
                    })
        except ProviderUnavailable:
            raise
        except Exception as error:
            metrics.failed_units.append({
                "unit_id": unit.unit_id,
                "reason": str(error),
            })


# Final per-unit outcome -> failure category reported in the tables.
UNIT_FAILURE_CATEGORY = {
    "dependency_missing": "dependency_not_translated",
    "no_candidate": "no_candidate",
    "compile_failed": "compile_failed",
    "rejected_policy": "policy_rejected",
    "llm_error": "llm_error",
    "not_harnessable": "behavioral_validation_unavailable",
    "harness_build_failed": "behavioral_validation_unavailable",
    "insufficient_defined_inputs": "c_oracle_undefined_behavior",
    "c_oracle_timeout": "c_oracle_timeout",
    "failed": "behavior_mismatch",
    "crate_validation_failed": "validation_failed",
    "missing": "missing_from_output",
    "interface_mismatch": "interface_mismatch",
    "clippy_failed": "clippy_failed",
}


def _clippy_decision(
    validation,
    root: Path,
    config: SafeMapConfig,
    unit_functions: dict[str, set[str]],
    dependencies: dict[str, list[str]],
) -> tuple[bool, set[str]]:
    """(crate passes Clippy, units rejected by it).

    With per-unit Clippy, an error inside a unit's function rejects that unit
    and every unit that calls it; an error anywhere else still fails the crate.
    """
    if validation.clippy.status in {"passed", "skipped"}:
        return True, set()
    if not config.validation.per_unit_clippy:
        return False, set()
    locations = clippy_error_lines(validation.clippy)
    if not locations:
        return False, set()
    owner = {name.removeprefix("r#"): unit_id for unit_id, names in unit_functions.items() for name in names}
    spans: dict[str, list[tuple[str, int, int]]] = {}
    rejected = set()
    for file, line in locations:
        path = root / file
        if not path.is_file():
            return False, set()
        if file not in spans:
            spans[file] = function_spans(path.read_text(encoding="utf-8", errors="replace"))
        name = next((name for name, first, last in spans[file] if first <= line <= last), None)
        if name not in owner:
            return False, set()
        rejected.add(owner[name])
    changed = True
    while changed:
        callers = {unit_id for unit_id, deps in dependencies.items() if rejected & set(deps)}
        changed = not callers <= rejected
        rejected |= callers
    return True, rejected


def _unit_engine(
    project: ProjectInfo,
    analysis: CAnalysis,
    units: list[TranslationUnit],
    plans: list[MigrationPlan],
    eligibility,
    store: ArtifactStore,
    config: SafeMapConfig,
    client: LLMClient | None,
    baseline_metrics,
    final_root: Path,
) -> RunMetrics:
    """Per-unit synthesis, compile gating, and per-unit acceptance."""
    llm = None
    if config.translation.use_llm:
        llm = client or build_client(config.llm)
    outcomes = synthesize_units(
        analysis, units, plans, final_root, store,
        project_name=project.project_name,
        source_files=[*project.c_files, *project.header_files],
        client=llm,
        max_repair_attempts=(
            config.translation.max_repair_attempts
            if config.translation.use_validation_feedback else 0
        ),
        guided=config.translation.prompt_guidance,
        behavior_check=_feedback_check(project, analysis, store, config, final_root, plans),
        max_behavior_retries=config.translation.max_behavior_retries,
        behavior_samples=config.translation.behavior_samples,
        sample_temperature=config.translation.sample_temperature,
    )
    store.write_json("synthesis/summary.json", [item.to_dict() for item in outcomes])
    if getattr(llm, "switches", None):
        store.write_json("synthesis/provider_switches.json", llm.switches)
    return _score_unit_crate(
        project, analysis, units, plans, eligibility, store, config,
        baseline_metrics, final_root, outcomes,
    )


def _feedback_check(project, analysis, store, config, final_root, plans):
    """Per-unit differential check for LLM behavior feedback, on a seed that
    final acceptance does not use (feedback never shows acceptance inputs)."""
    feedback = config.translation.max_behavior_retries or config.translation.behavior_samples > 1
    if (not feedback or len(project.c_files) != 1
            or not config.validation.run_differential_tests):
        return None

    def check(plan):
        # A handle unit is tested with the rest of its group (all plans); a
        # recursive group member by member.
        scope = [plan] + [item for item in plans if item.unit_id != plan.unit_id] if plan.handle_role else [plan]
        results = validate_units(
            Path(project.c_files[0]), final_root, store.path(f"validation/feedback/{plan.unit_id}"),
            analysis.functions, expand_members(scope), analysis.structs, member_ids([plan], [plan.unit_id]),
            cases=config.validation.differential_test_inputs,
            seed=config.validation.seed + 7919,
            include_dirs=project.include_dirs,
        )
        return merge_all([plan], results).get(plan.unit_id)
    return check


def _score_unit_crate(
    project: ProjectInfo,
    analysis: CAnalysis,
    units: list[TranslationUnit],
    plans: list[MigrationPlan],
    eligibility,
    store: ArtifactStore,
    config: SafeMapConfig,
    baseline_metrics,
    final_root: Path,
    outcomes,
) -> RunMetrics:
    """Validate the synthesized crate and decide acceptance per unit."""
    metrics = RunMetrics(
        project=project.project_name,
        baseline=baseline_metrics,
        baseline_compile=_compile_status(store.path("baseline/compile.json")),
        total_units=len(units),
    )
    _apply_eligibility_metrics(metrics, eligibility)
    _apply_synthesis_metrics(metrics, plans, [])
    plan_by_unit = {plan.unit_id: plan for plan in plans}
    eligible = {"safe_translatable", "safe_translatable_with_api_change"}
    for plan in plans:
        # Ineligible units are already counted by eligibility category; count
        # only candidates the planner could not give a safe interface.
        if plan.status != "planned" and plan.eligibility in eligible:
            category = "type_mapping_unresolved" if plan.signature_issues else "not_planned"
            metrics.failure_categories[category] = metrics.failure_categories.get(category, 0) + 1
            metrics.unit_outcomes[plan.unit_id] = category
    for outcome in outcomes:
        metrics.llm_calls += outcome.llm_calls
        metrics.llm_input_tokens += outcome.input_tokens
        metrics.llm_output_tokens += outcome.output_tokens
        metrics.repair_attempts += max(0, outcome.llm_calls - 1)
        if outcome.source.startswith("rule:"):
            metrics.migrated_idioms[outcome.source] = metrics.migrated_idioms.get(outcome.source, 0) + 1
    metrics.generated_unit_ids = sorted(
        item.unit_id for item in outcomes
        if item.status in {"compiled", "compile_failed", "rejected_policy"}
    )
    metrics.generated_units = len(metrics.generated_unit_ids)
    compiled = [item.unit_id for item in outcomes if item.status == "compiled"]
    final = {item.unit_id: item.status for item in outcomes}
    if not (final_root / "Cargo.toml").exists():
        _count_unit_failures(metrics, final)
        metrics.unit_outcomes.update(final)
        return metrics
    validation = validate_project(final_root, config.validation)
    metrics.safemap = analyze_rust_path(final_root)
    metrics.residual_unsafe = classify_residual_unsafe(final_root)
    metrics.safemap_compile = validation.compile.status == "passed"
    clippy_ok, lint_rejected = _clippy_decision(
        validation, final_root, config,
        {unit.unit_id: {unit.rust_function, unit.c_function, *unit.members} for unit in units},
        {unit.unit_id: unit.dependencies for unit in units},
    )
    crate_ok = (
        metrics.safemap_compile
        and clippy_ok
        and metrics.safemap.unsafe_blocks == 0
        and metrics.safemap.unsafe_functions == 0
        and metrics.safemap.extern_c_blocks == 0
    )
    behaviors = {}
    checkable = [unit_id for unit_id in compiled if unit_id not in lint_rejected]
    if crate_ok and checkable and config.validation.run_differential_tests and len(project.c_files) == 1:
        behaviors = merge_all(plans, validate_units(
            Path(project.c_files[0]), final_root, store.path("validation/units"),
            analysis.functions, expand_members(plans), analysis.structs, member_ids(plans, checkable),
            cases=config.validation.differential_test_inputs,
            seed=config.validation.seed,
            extra_inputs=load_extra_inputs(config.validation.extra_inputs),
            include_dirs=project.include_dirs,
        ))
    store.write_json("validation/results.json", validation)
    store.write_json("validation/unit_behavior.json", {key: item.to_dict() for key, item in behaviors.items()})
    raw_pointer_api = re.compile(r"\*(?:const|mut)\s")
    for unit_id in compiled:
        signature = plan_by_unit[unit_id].target_signature
        if not crate_ok or raw_pointer_api.search(signature):
            final[unit_id] = "crate_validation_failed"
            continue
        if unit_id in lint_rejected:
            final[unit_id] = "clippy_failed"
            continue
        metrics.compiled_unit_ids.append(unit_id)
        metrics.policy_safe_unit_ids.append(unit_id)
        behavior = behaviors.get(unit_id)
        if behavior is None:
            final[unit_id] = "not_harnessable"
        elif behavior.status == "passed":
            final[unit_id] = "accepted"
            metrics.behaviorally_validated_unit_ids.append(unit_id)
            if behavior.harness == "sequence":
                metrics.sequence_validated_unit_ids.append(unit_id)
            if behavior.no_observable_output:
                metrics.no_observable_output_unit_ids.append(unit_id)
            if plan_by_unit[unit_id].members:
                metrics.recursive_group_unit_ids.append(unit_id)
                metrics.caller_tested_member_ids += [f"{unit_id}#{name}" for name in behavior.caller_tested]
        else:
            final[unit_id] = behavior.status
    # A refused internal helper written inside an accepted unit: reported, not accepted.
    unit_of_function = {plan.function: plan.unit_id for plan in plans}
    helpers = sorted({
        unit_of_function[name] for unit_id, status in final.items() if status == "accepted"
        for name in plan_by_unit[unit_id].bundled_helpers if name in unit_of_function
    })
    for unit_id in helpers:
        final[unit_id] = "bundled"
    metrics.bundled_unit_ids = helpers
    metrics.compile_success_units = len(metrics.compiled_unit_ids)
    metrics.policy_safe_units = len(metrics.policy_safe_unit_ids)
    metrics.behaviorally_validated_units = len(metrics.behaviorally_validated_unit_ids)
    metrics.differential_pass_units = metrics.behaviorally_validated_units
    metrics.fully_safe_accepted_unit_ids = list(metrics.behaviorally_validated_unit_ids)
    metrics.fully_safe_accepted_units = len(metrics.fully_safe_accepted_unit_ids)
    metrics.fully_safe_translation_unit_acceptance_rate = (
        metrics.fully_safe_accepted_units / metrics.eligible_units
        if metrics.eligible_units else 0.0
    )
    checked = [item for item in behaviors.values() if item.defined_cases]
    if checked:
        matched = sum(item.matched for item in checked)
        metrics.differential_pass_rate = matched / sum(item.defined_cases for item in checked)
    _count_unit_failures(metrics, final)
    metrics.unit_outcomes.update(final)
    metrics.maintainability = _maintainability(final_root)
    store.write_json("analysis/final_rust.json", metrics.safemap)
    return metrics


def _score_direct_crate(
    project, analysis, units, contract, config, validation, rust_metrics, final_root: Path, work: Path,
    *, seed: int, extra_inputs: dict,
) -> tuple[bool, dict[str, str], list[str], dict]:
    """(crate passes, status of each unit refused before testing, tested units,
    their behaviour) of a whole-library translation."""
    src = final_root / "src"
    written = next((src / name for name in ("lib.rs", "main.rs") if (src / name).is_file()), None)
    # A one-shot translation of a C program is a binary (main.rs) whose
    # functions are private. Score it as a library: the same code, with
    # top-level functions made public so the harness can call them.
    source = (
        re.sub(r"(?m)^fn\s", "pub fn ", written.read_text(encoding="utf-8"))
        if written else ""
    )
    clippy_ok, lint_rejected = _clippy_decision(
        validation, final_root, config,
        {plan.unit_id: {plan.function, *(m.function for m in plan.members)} for plan in contract},
        {unit.unit_id: unit.dependencies for unit in units},
    )
    crate_ok = (
        validation.compile.status == "passed"
        and clippy_ok
        and rust_metrics is not None
        and rust_metrics.unsafe_blocks == 0
        and rust_metrics.unsafe_functions == 0
        and rust_metrics.extern_c_blocks == 0
    )
    final: dict[str, str] = {}
    matching = []
    for plan in contract:
        # A recursive group needs every planned member, each with its signature.
        wanted = [(m.function, m.target_signature) for m in plan.members if m.status == "planned"] or [
            (plan.function, plan.target_signature)]
        found = [re.search(rf"pub\s+fn\s+(?:r#)?{re.escape(rust_identifier(name).removeprefix('r#'))}\s*[(<]", source) for name, _ in wanted]
        if any(item is None for item in found):
            final[plan.unit_id] = "missing"
        elif any(
            call_interface(source[item.start():].split("{", 1)[0]) != call_interface(signature)
            for item, (_, signature) in zip(found, wanted)
        ):
            final[plan.unit_id] = "interface_mismatch"
        elif not crate_ok:
            final[plan.unit_id] = "crate_validation_failed"
        elif plan.unit_id in lint_rejected:
            final[plan.unit_id] = "clippy_failed"
        else:
            matching.append(plan.unit_id)
    behaviors = {}
    if matching and len(project.c_files) == 1 and config.validation.run_differential_tests:
        scoring = work / "direct_lib"
        shutil.copytree(final_root, scoring, ignore=shutil.ignore_patterns("target"), dirs_exist_ok=True)
        (scoring / "src" / "main.rs").unlink(missing_ok=True)
        (scoring / "src" / "lib.rs").write_text(source, encoding="utf-8")
        scored = [plan for plan in contract if plan.unit_id in matching]
        behaviors = merge_all(scored, validate_units(
            Path(project.c_files[0]), scoring, work / "units",
            # Only signature-matching plans: a handle group is built from these.
            analysis.functions, expand_members(scored),
            analysis.structs, member_ids(scored, matching),
            cases=config.validation.differential_test_inputs,
            seed=seed,
            extra_inputs=extra_inputs,
            include_dirs=project.include_dirs,
        ))
    return crate_ok, final, matching, behaviors


def _direct_unit_acceptance(
    project: ProjectInfo,
    analysis: CAnalysis,
    units: list[TranslationUnit],
    store: ArtifactStore,
    config: SafeMapConfig,
    metrics: RunMetrics,
    validation,
    final_root: Path,
) -> None:
    """Score a one-shot whole-file translation with the per-unit policy.

    The baseline never sees SafeMAP's plans. Its functions are evaluated
    against the planned interfaces, which define what the differential
    harness can call; a function with a different signature is recorded as
    `interface_mismatch` rather than silently dropped.
    """
    crate_ok, final, matching, behaviors = _score_direct_crate(
        project, analysis, units, _direct_contract(analysis, units, config), config, validation,
        metrics.safemap, final_root, store.path("validation"), seed=config.validation.seed,
        extra_inputs=load_extra_inputs(config.validation.extra_inputs),
    )
    store.write_json("validation/unit_behavior.json", {key: item.to_dict() for key, item in behaviors.items()})
    accepted = []
    for unit_id in matching:
        behavior = behaviors.get(unit_id)
        final[unit_id] = (
            "accepted" if behavior is not None and behavior.status == "passed"
            else behavior.status if behavior is not None else "not_harnessable"
        )
        if final[unit_id] == "accepted":
            accepted.append(unit_id)
            if behavior.harness == "sequence":
                metrics.sequence_validated_unit_ids.append(unit_id)
            if behavior.no_observable_output:
                metrics.no_observable_output_unit_ids.append(unit_id)
    metrics.compiled_unit_ids = matching if crate_ok else []
    metrics.compile_success_units = len(metrics.compiled_unit_ids)
    metrics.policy_safe_unit_ids = list(metrics.compiled_unit_ids)
    metrics.policy_safe_units = len(metrics.policy_safe_unit_ids)
    metrics.behaviorally_validated_unit_ids = accepted
    metrics.behaviorally_validated_units = len(accepted)
    metrics.differential_pass_units = len(accepted)
    metrics.fully_safe_accepted_unit_ids = list(accepted)
    metrics.fully_safe_accepted_units = len(accepted)
    metrics.fully_safe_translation_unit_acceptance_rate = (
        len(accepted) / metrics.eligible_units if metrics.eligible_units else 0.0
    )
    metrics.failure_categories.pop("validation_failed", None)
    metrics.failure_categories.pop("behavioral_validation_missing_or_failed", None)
    _count_unit_failures(metrics, final)
    metrics.unit_outcomes.update(final)


def _draft_scorer(project, analysis, units, contract, store: ArtifactStore, config: SafeMapConfig):
    """Scores a draft like the final acceptance, on another seed and without the
    frozen LLM-written inputs, and words what a repair could fix."""
    def score(rust: str, label: str) -> DraftScore:
        root = store.path(f"drafts/{label}/rust")
        _write_direct_crate(root, project, rust)
        validation = validate_project(root, config.validation)
        crate_ok, refused, matching, behaviors = _score_direct_crate(
            project, analysis, units, contract, config, validation, analyze_rust_path(root), root,
            store.path(f"drafts/{label}/validation"), seed=config.validation.seed + 7919, extra_inputs={},
        )
        store.write_json(f"drafts/{label}/unit_behavior.json", {k: v.to_dict() for k, v in behaviors.items()})
        problems = []
        check = validation.compile if validation.compile.status != "passed" else validation.clippy
        if not crate_ok or "clippy_failed" in refused.values():
            errors = [
                item.rendered or item.message
                for item in parse_cargo_diagnostics(check.command.stdout if check.command else "")
                if item.level == "error"
            ]
            errors = list(dict.fromkeys(errors)) or [check.reason or (check.command.stderr if check.command else "")]
            problems.append("cargo check or cargo clippy reports errors:\n" + "\n".join(errors))
        for plan in contract:
            signatures = [m.target_signature for m in plan.members if m.status == "planned"] or [plan.target_signature]
            behavior = behaviors.get(plan.unit_id)
            if plan.function != "main" and refused.get(plan.unit_id) in {"missing", "interface_mismatch"}:
                problems.append("Missing, or not public with exactly this signature:\n" + "\n".join(signatures))
            elif behavior is not None and behavior.status == "failed" and behavior.first_mismatch:
                problems.append(f"`{plan.function}`: {feedback_for(plan, behavior)}")
        return DraftScore(
            sum(item.status == "passed" for item in behaviors.values()), problems,
            compiles=validation.compile.status == "passed",
        )
    return score


def _direct_contract(analysis, units, config) -> list:
    """The planned interfaces both SafeMAP and the one-shot baseline must meet."""
    return [
        plan for plan in create_migration_plans(
            analysis, units, config.translation.automatic_confidence_threshold,
            use_handles=config.translation.handle_sequences,
            use_bundles=config.translation.unit_bundles,
        )
        if plan.status == "planned"
    ]


def _count_unit_failures(metrics: RunMetrics, final: dict[str, str]) -> None:
    for unit_id, status in final.items():
        if status in {"accepted", "compiled", "bundled"}:
            continue
        category = UNIT_FAILURE_CATEGORY.get(status, status)
        metrics.failure_categories[category] = metrics.failure_categories.get(category, 0) + 1
        metrics.failed_units.append({"unit_id": unit_id, "reason": status})


def _find_function_file(root: Path, name: str) -> Path | None:
    import re
    pattern = re.compile(
        rf"\bfn\s+(?:r#)?{re.escape(name)}\s*(?:<|\()"
    )
    for file in sorted(root.rglob("*.rs")):
        if "target" in file.relative_to(root).parts:
            continue
        if pattern.search(file.read_text(encoding="utf-8", errors="replace")):
            return file
    return None


def _compile_status(path: Path) -> bool | None:
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    return data.get("status") == "passed"


def _write_reports(store: ArtifactStore, metrics: RunMetrics) -> None:
    store.write_json("reports/metrics.json", metrics)
    store.write_text("reports/report.md", generate_markdown(metrics))
    store.write_text("reports/comparison.csv", comparison_csv(metrics))


def _apply_eligibility_metrics(metrics: RunMetrics, eligibility) -> None:
    metrics.eligibility_counts = {}
    metrics.candidate_decision_counts = {}
    for item in eligibility:
        metrics.eligibility_counts[item.category] = (
            metrics.eligibility_counts.get(item.category, 0) + 1
        )
        if item.eligible_for_safe_translation:
            metrics.eligible_units += 1
        elif item.category in {"unsupported", "unsafe_required", "requires_manual_refactor"}:
            metrics.failure_categories[item.category] = (
                metrics.failure_categories.get(item.category, 0) + 1
            )
        metrics.candidate_decision_counts[item.candidate_decision] = (
            metrics.candidate_decision_counts.get(item.candidate_decision, 0) + 1
        )
    metrics.candidate_safe_units = metrics.candidate_decision_counts.get(
        "candidate_safe", 0
    )


def _apply_synthesis_metrics(
    metrics: RunMetrics,
    plans: list[MigrationPlan],
    synthesized_units: list[str],
) -> None:
    metrics.synthesis_support_counts = {}
    for plan in plans:
        metrics.synthesis_support_counts[plan.synthesis_support] = (
            metrics.synthesis_support_counts.get(plan.synthesis_support, 0) + 1
        )
    metrics.synthesis_supported_units = metrics.synthesis_support_counts.get(
        "implemented_support", 0
    )
    metrics.generated_unit_ids = sorted(set(synthesized_units))
    metrics.generated_units = len(metrics.generated_unit_ids)


def _apply_safe_acceptance(
    metrics: RunMetrics,
    plans: list[MigrationPlan],
    validation,
    final_root: Path,
) -> None:
    final = metrics.safemap
    compile_ok = validation.compile.status == "passed"
    tests_ok = validation.tests.status in {"passed", "skipped"}
    clippy_ok = validation.clippy.status in {"passed", "skipped"}
    policy_safe_project = (
        compile_ok
        and tests_ok
        and clippy_ok
        and final is not None
        and final.unsafe_blocks == 0
        and final.unsafe_functions == 0
        and final.extern_c_blocks == 0
        and final.raw_pointer_public_api_count == 0
    )
    planned_eligible = [
        plan.unit_id for plan in plans
        if plan.eligibility in {"safe_translatable", "safe_translatable_with_api_change"}
        and plan.status == "planned"
        and _find_function_file(final_root, plan.function) is not None
    ]
    if compile_ok:
        metrics.compile_success_units = len(planned_eligible)
    if tests_ok:
        metrics.test_pass_units = len(planned_eligible)
    if validation.differential.status == "passed":
        metrics.differential_pass_units = len(planned_eligible)
    if policy_safe_project:
        metrics.policy_safe_unit_ids = list(planned_eligible)
        metrics.policy_safe_units = len(planned_eligible)
    elif planned_eligible:
        metrics.failure_categories["validation_failed"] = (
            metrics.failure_categories.get("validation_failed", 0) + len(planned_eligible)
        )
    behavioral_ok = (
        policy_safe_project
        and validation.differential.status == "passed"
        and validation.c_sanitizers.status == "passed"
    )
    if behavioral_ok:
        metrics.behaviorally_validated_unit_ids = list(planned_eligible)
        metrics.behaviorally_validated_units = len(planned_eligible)
        metrics.fully_safe_accepted_unit_ids = list(planned_eligible)
        metrics.fully_safe_accepted_units = len(planned_eligible)
    elif policy_safe_project and planned_eligible:
        category = (
            "c_oracle_undefined_behavior"
            if validation.c_sanitizers.status == "failed"
            else "behavioral_validation_missing_or_failed"
        )
        metrics.failure_categories[category] = (
            metrics.failure_categories.get(category, 0) + len(planned_eligible)
        )
    metrics.fully_safe_translation_unit_acceptance_rate = (
        metrics.fully_safe_accepted_units / metrics.eligible_units
        if metrics.eligible_units else 0.0
    )
    metrics.raw_pointer_public_api_count = {
        "baseline_c2rust": (
            metrics.baseline.raw_pointer_public_api_count if metrics.baseline else 0
        ),
        "safemap_final": (
            metrics.safemap.raw_pointer_public_api_count if metrics.safemap else 0
        ),
    }


def _write_unit_decisions(
    store: ArtifactStore,
    project: ProjectInfo,
    analysis: CAnalysis,
    units: list[TranslationUnit],
    eligibility,
    plans: list[MigrationPlan],
    metrics: RunMetrics,
) -> None:
    metadata = {}
    expected_path = Path(project.root) / "expected.json"
    if expected_path.is_file():
        metadata = json.loads(expected_path.read_text(encoding="utf-8"))
    targets = set()
    primary = metadata.get("primary_function")
    if primary:
        targets.add(str(primary))
    expected_functions = metadata.get("expected_functions")
    if isinstance(expected_functions, dict):
        targets.update(str(name) for name in expected_functions)
    entrypoints = set(project.detected_entrypoints)
    entrypoints.add("main")

    eligibility_by_function = {item.function: item for item in eligibility}
    plans_by_unit = {plan.unit_id: plan for plan in plans}
    generated = set(metrics.generated_unit_ids)
    policy_safe = set(metrics.policy_safe_unit_ids)
    behaviorally_validated = set(metrics.behaviorally_validated_unit_ids)
    decisions = []
    for unit in units:
        plan = plans_by_unit.get(unit.unit_id)
        item = eligibility_by_function.get(unit.c_function)
        function = unit.c_function
        role = (
            "declared_target"
            if function in targets
            else "entry_point"
            if function in entrypoints
            else "helper"
        )
        decisions.append({
            "project": project.project_name,
            "unit_id": unit.unit_id,
            "function": function,
            "members": unit.members,
            "role": role,
            "analysis_backend": analysis.analysis_backend,
            "legacy_eligibility": item.category if item else "unknown",
            "candidate_decision": (
                item.candidate_decision if item else "unknown"
            ),
            "candidate_reasons": item.reasons if item else ["Missing decision"],
            "synthesis_support": (
                plan.synthesis_support if plan else "not_applicable"
            ),
            "synthesis_rule": plan.synthesis_rule if plan else None,
            "plan_status": plan.status if plan else "missing",
            "generated": unit.unit_id in generated,
            "compile_passed": (
                unit.unit_id in set(metrics.compiled_unit_ids)
                if metrics.unit_outcomes
                else unit.unit_id in policy_safe
                or unit.unit_id in set(metrics.generated_unit_ids)
                and metrics.safemap_compile is True
            ),
            "policy_safe": unit.unit_id in policy_safe,
            "behaviorally_validated": unit.unit_id in behaviorally_validated,
            "unit_outcome": metrics.unit_outcomes.get(unit.unit_id, plan.status if plan else "missing"),
            "signature_issues": plan.signature_issues if plan else [],
        })
    store.write_json("analysis/unit_decisions.json", decisions)

    unit_by_member = {
        member: unit
        for unit in units
        for member in unit.members
    }
    function_decisions = []
    for function in analysis.functions:
        unit = unit_by_member.get(function.name)
        plan = plans_by_unit.get(unit.unit_id) if unit else None
        item = eligibility_by_function.get(function.name)
        unit_id = unit.unit_id if unit else None
        role = (
            "declared_target"
            if function.name in targets
            else "entry_point"
            if function.name in entrypoints
            else "helper"
        )
        function_decisions.append({
            "project": project.project_name,
            "function": function.name,
            "source_file": function.file,
            "start_line": function.start_line,
            "end_line": function.end_line,
            "unit_id": unit_id,
            "role": role,
            "analysis_backend": analysis.analysis_backend,
            "analysis_backend_reason": analysis.analysis_backend_reason,
            "legacy_eligibility": item.category if item else "unknown",
            "candidate_decision": (
                item.candidate_decision if item else "unknown"
            ),
            "candidate_reasons": item.reasons if item else ["Missing decision"],
            "unsupported_features": (
                item.unsupported_features if item else []
            ),
            "pointer_roles": item.pointer_roles if item else {},
            "synthesis_support": (
                plan.synthesis_support if plan else "not_applicable"
            ),
            "synthesis_rule": plan.synthesis_rule if plan else None,
            "generated": bool(unit_id and unit_id in generated),
            "policy_safe": bool(unit_id and unit_id in policy_safe),
            "behaviorally_validated": bool(
                unit_id and unit_id in behaviorally_validated
            ),
        })
    store.write_json("analysis/function_decisions.json", function_decisions)


def _apply_research_metric_maps(metrics: RunMetrics) -> None:
    metrics.unsafe_blocks = {
        "baseline_c2rust": metrics.baseline.unsafe_blocks if metrics.baseline else 0,
        "safemap_final": metrics.safemap.unsafe_blocks if metrics.safemap else 0,
    }
    metrics.unsafe_functions = {
        "baseline_c2rust": metrics.baseline.unsafe_functions if metrics.baseline else 0,
        "safemap_final": metrics.safemap.unsafe_functions if metrics.safemap else 0,
    }
    metrics.raw_pointer_count = {
        "baseline_c2rust": metrics.baseline.raw_pointer_types if metrics.baseline else 0,
        "safemap_final": metrics.safemap.raw_pointer_types if metrics.safemap else 0,
    }
    if not metrics.raw_pointer_public_api_count:
        metrics.raw_pointer_public_api_count = {
            "baseline_c2rust": (
                metrics.baseline.raw_pointer_public_api_count if metrics.baseline else 0
            ),
            "safemap_final": (
                metrics.safemap.raw_pointer_public_api_count if metrics.safemap else 0
            ),
        }
    metrics.idiom_migrations = {
        "pointer_length_array_to_slice": metrics.migrated_idioms.get("pointer_length_array", 0),
        "output_parameter_to_return": metrics.migrated_idioms.get("output_parameter", 0),
        "nullable_pointer_to_option": metrics.migrated_idioms.get("nullable_pointer", 0),
        "error_code_to_result": metrics.migrated_idioms.get("error_code_return", 0),
        "malloc_free_to_vec_or_box": metrics.migrated_idioms.get("manual_allocation", 0),
        "c_string_to_str": metrics.migrated_idioms.get("c_string", 0),
        "boolean_int_to_bool": metrics.migrated_idioms.get("boolean_int", 0),
    }


def _record_synthesized_idioms(
    metrics: RunMetrics,
    plans: list[MigrationPlan],
    synthesized_units: list[str],
) -> None:
    generated = set(synthesized_units)
    for plan in plans:
        if plan.unit_id not in generated:
            continue
        for pattern in plan.patterns:
            metrics.migrated_idioms[pattern.pattern] = (
                metrics.migrated_idioms.get(pattern.pattern, 0) + 1
            )


def _record_tool_versions(store: ArtifactStore) -> None:
    commands = {
        "python": ["python3", "--version"],
        "clang": ["clang", "--version"],
        "c2rust": ["c2rust", "--version"],
        "cargo": ["cargo", "--version"],
        "rustc": ["rustc", "--version"],
    }
    image = os.getenv("SAFEMAP_C2RUST_DOCKER_IMAGE")
    if image:
        commands["c2rust_docker_image"] = [
            "docker", "image", "inspect", "--format", "{{.Id}}", image,
        ]
        commands["c2rust_in_image"] = [
            "docker", "run", "--rm", "--network=none", image, "c2rust", "--version",
        ]
    versions = {}
    for name, command in commands.items():
        result = run_command(command, store.root)
        versions[name] = {
            "status": result.status,
            "version": (result.stdout or result.stderr).splitlines()[:1],
            "reason": result.reason,
        }
    store.write_json("tool_versions.json", versions)


def _project_loc(project: ProjectInfo) -> int:
    return sum(
        len(Path(file).read_text(encoding="utf-8", errors="replace").splitlines())
        for file in project.c_files
    )


def _direct_llm_translation(
    project: ProjectInfo,
    final_root: Path,
    client: LLMClient,
    store: ArtifactStore,
    llm_config: LLMConfig,
    contract: list | None = None,
    structs: list | None = None,
    *,
    calls: int = 1,
    repair: bool = False,
    score=None,
) -> dict[str, int | str]:
    # The baseline gets the same interfaces SafeMAP is tested through, and
    # nothing else of SafeMAP's analysis, plans, rules, or repair loop.
    # main keeps Rust's entry-point signature in a binary, so it is not listed.
    # Every planned member of a recursive group is listed: all are required.
    interfaces = "".join(
        f"{signature}\n" for plan in contract or [] if plan.function != "main"
        for signature in [m.target_signature for m in plan.members if m.status == "planned"] or [plan.target_signature]
    )
    # Types those signatures mention, exactly as the harness constructs them.
    # Library-built structs (handles) are the model's to define, as for SafeMAP.
    handle_types = sorted({name for plan in contract or [] for name in plan.handle_types})
    types = render_struct_prelude(structs or [], contract or [], exclude=set(handle_types))
    sources = "\n\n".join(
        f"// FILE: {Path(file).name}\n"
        + Path(file).read_text(encoding="utf-8", errors="replace")
        for file in [*project.header_files, *project.c_files]
    )
    rules = (
        "Return only one complete Rust source file, without Markdown fences or prose. "
        "The crate must compile with #![forbid(unsafe_code)]. Do not use unsafe, "
        "unsafe fn, unsafe impl, extern \"C\", *const, or *mut. Avoid external crates."
    )
    if interfaces:
        # Same task as SafeMAP: the planned functions, interfaces, and types.
        prompt = (
            "Translate the following C functions into fully safe, idiomatic Rust, "
            "preserving their observable behavior. " + rules
            + " Give the functions exactly these public signatures (same names as in C):\n\n"
            + interfaces
            + ("\nDefine these types exactly as written:\n\n" + types + "\n" if types else "")
            + (
                "\nDefine your own safe Rust types, with exactly these names, for the C structs "
                + ", ".join(f"`{name}`" for name in handle_types)
                + " (the library builds them; they are tested only through the functions above).\n"
                if handle_types else ""
            )
            + "\nYou may add private helper functions. You do not need to translate any "
            "other C function.\n\n" + sources
        )
    else:
        prompt = (
            "Translate this small C program into fully safe, idiomatic Rust while "
            "preserving its observable behavior. " + rules + "\n\n" + sources
        )
    usage = {"input_tokens": 0, "output_tokens": 0, "calls": 0, "model": None}

    def ask(text: str, label: str) -> str:
        response = _direct_request(client, text, label, store, llm_config)
        usage["calls"] += 1
        usage["input_tokens"] += response.input_tokens
        usage["output_tokens"] += response.output_tokens
        usage["model"] = response.model
        return response.text

    def ask_or_none(text: str, label: str) -> str | None:
        try:
            return ask(text, label)
        except ProviderUnavailable:
            raise
        except Exception:  # a timeout costs this call, not the drafts before it
            usage["calls"] += 1
            return None

    if calls == 1:
        rust = _parse_direct_response(ask(prompt, "direct_translation"))
    else:
        rust = draft_and_repair(prompt, ask_or_none, _parse_direct_response, score, store, calls=calls, repair=repair)
    _write_direct_crate(final_root, project, rust)
    return usage


def _direct_request(client: LLMClient, prompt: str, label: str, store: ArtifactStore, llm_config: LLMConfig):
    log = "logs/direct_llm_call.json" if label == "direct_translation" else f"logs/{label}_call.json"
    store.write_text(f"prompts/{label}.txt", prompt)
    call_record = {
        "schema_version": "safemap.llm_call.v1",
        "baseline": "direct_llm_c_to_safe_rust",
        "provider": llm_config.provider,
        "requested_model": llm_config.model,
        "base_url": llm_config.base_url,
        "temperature": llm_config.temperature,
        "effort": llm_config.effort,
        "max_tokens": llm_config.direct_max_tokens,
        "timeout_seconds": llm_config.direct_timeout_seconds,
        "retry_index": 0,
        "total_attempts": 1,
        "system_prompt": None,
        "prompt_path": f"prompts/{label}.txt",
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "response_path": None,
        "status": "requested",
        "response_model": None,
        "input_tokens": None,
        "output_tokens": None,
        "failure": None,
    }
    store.write_json(log, call_record)
    try:
        response = client.generate(
            prompt,
            max_tokens=llm_config.direct_max_tokens,
            timeout=llm_config.direct_timeout_seconds,
        )
    except Exception as error:
        call_record["status"] = "failed"
        call_record["failure"] = {
            "type": type(error).__name__,
            "message": str(error),
        }
        store.write_json(log, call_record)
        raise
    store.write_text(f"responses/{label}.txt", response.text)
    call_record.update({
        "status": "completed",
        "response_path": f"responses/{label}.txt",
        "response_model": response.model,
        "input_tokens": response.input_tokens,
        "output_tokens": response.output_tokens,
    })
    store.write_json(log, call_record)
    return response


def _parse_direct_response(text: str) -> str:
    rust = text.strip()
    if rust.startswith("```"):
        lines = rust.splitlines()
        rust = "\n".join(lines[1:-1])
    reject_forbidden_constructs(rust)
    if "fn " not in rust or "{" not in rust:
        raise ValueError("Direct LLM translation did not return Rust source")
    if "#![forbid(unsafe_code)]" not in rust:
        rust = "#![forbid(unsafe_code)]\n\n" + rust
    return rust


def _write_direct_crate(final_root: Path, project: ProjectInfo, rust: str) -> None:
    source_dir = final_root / "src"
    source_dir.mkdir(parents=True, exist_ok=True)
    has_main = "fn main" in rust
    (source_dir / ("main.rs" if has_main else "lib.rs")).write_text(rust + "\n", encoding="utf-8")
    (final_root / "Cargo.toml").write_text(
        "[package]\n"
        f'name = "{crate_name(project.project_name)}"\n'
        'version = "0.1.0"\n'
        'edition = "2021"\n\n'
        "[dependencies]\n",
        encoding="utf-8",
    )


def _unguided_plans(units: list[TranslationUnit]) -> list[MigrationPlan]:
    return [
        MigrationPlan(
            unit_id=unit.unit_id,
            target_signature="Preserve the current Rust signature exactly",
            patterns=[PatternMigration(
                pattern="unguided_rewrite",
                original="C2Rust-generated function",
                replacement="Safer idiomatic Rust",
                confidence=1.0,
            )],
            constraints=[
                "Preserve observable C behavior",
                "Avoid unsafe where possible",
            ],
            validation_requirements=["cargo check", "cargo test"],
            function=unit.c_function,
        )
        for unit in units
    ]


def _maintainability(root: Path) -> dict:
    import re
    sources = [
        file.read_text(encoding="utf-8", errors="replace")
        for file in sorted(root.rglob("*.rs"))
        if "target" not in file.relative_to(root).parts
    ]
    source = "\n".join(sources)
    function_count = len(re.findall(r"\bfn\s+[A-Za-z_]\w*\s*(?:<|\()", source))
    loc = sum(len(item.splitlines()) for item in sources)
    return {
        "lines_of_code": loc,
        "function_count": function_count,
        "average_function_length": round(loc / function_count, 2) if function_count else 0,
        "approximate_cyclomatic_complexity": cyclomatic_complexity(source),
    }
