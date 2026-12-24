from __future__ import annotations

import dataclasses
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


@dataclass
class ProjectConfig:
    name: str | None = None
    input: str | None = None


@dataclass
class TranslationConfig:
    mode: str = "safemap_full"
    use_c2rust: bool = True
    use_llm: bool = True
    use_static_guidance: bool = True
    use_pointer_roles: bool = True
    use_safe_signatures: bool = True
    use_dependency_grouping: bool = True
    use_idiom_plans: bool = True
    use_validation_feedback: bool = True
    forbid_unsafe: bool = True
    allow_c2rust_fallback_as_success: bool = False
    max_units: int | None = None
    max_repair_attempts: int = 5
    # LLM retries for a compiled unit that fails differential testing. The
    # counterexample comes from a different seed than final acceptance.
    max_behavior_retries: int = 0
    # Independent LLM samples per unit; the first that passes the feedback
    # check (never the acceptance inputs) is kept, else the one with the
    # fewest mismatches. 1 reproduces earlier configurations.
    behavior_samples: int = 1
    # Temperature for samples after the first (the first uses llm.temperature).
    sample_temperature: float = 0.7
    direct_llm_max_c_loc: int = 500
    # Whole-library translation: how many answers may be asked for, and whether
    # those after the first repair it with test feedback (else independent
    # drafts, the best one kept). 1 is the one-shot direct LLM baseline.
    direct_calls: int = 1
    direct_repair: bool = False
    automatic_confidence_threshold: float = 0.75
    # "unit": per-unit synthesis, compile gating, and per-unit acceptance.
    # "legacy": project-level paths kept for the C2Rust+LLM and direct-LLM
    # baselines.
    engine: str = "legacy"
    # Withhold analysis facts and the migration plan from LLM prompts (the
    # target signature is still given so the unit stays testable).
    prompt_guidance: bool = True
    # Plan units on library-built structs ("handles") and test them through
    # call sequences (v3). Off by default so v1/v2 runs are unchanged.
    handle_sequences: bool = False
    # Translate a recursive group as one unit and let a unit write refused
    # internal helpers privately (v3). Off by default.
    unit_bundles: bool = False


@dataclass
class LLMConfig:
    provider: str = "openai_compatible"
    model: str = "configurable-model-name"
    base_url: str = "https://api.openai.com/v1"
    temperature: float = 0.1
    max_tokens: int = 4096
    timeout_seconds: float = 120.0
    api_key_env: str = "OPENAI_API_KEY"
    # One-shot whole-file baseline: a full-file reply needs the model's whole
    # output budget, not the per-function limit.
    direct_max_tokens: int = 65536
    direct_timeout_seconds: float = 900.0
    # Providers to use, in order, once this one is out of quota. Each entry
    # overrides fields of this section (model, base_url, api_key_env, ...).
    fallbacks: list = field(default_factory=list)
    # claude_code_agent: where full agent transcripts are kept (audit trail).
    transcript_dir: str | None = None
    # claude_code providers: reasoning effort (`claude --effort`); None is the CLI's default.
    effort: str | None = None


@dataclass
class ValidationConfig:
    run_cargo_check: bool = True
    run_tests: bool = True
    run_clippy: bool = True
    # Reject only the units a Clippy error falls in (and their callers), not
    # the whole crate. Off by default so the frozen v2 protocol reproduces.
    per_unit_clippy: bool = False
    run_miri: bool = False
    run_differential_tests: bool = True
    run_c_sanitizers: bool = True
    cargo_check: bool | None = None
    cargo_test: bool | None = None
    clippy: bool | None = None
    miri: bool | None = None
    differential_testing: bool | None = None
    differential_test_inputs: int = 1000
    # Frozen LLM-written inputs (scripts/generate_llm_inputs.py), added at
    # acceptance only; never shown to the repair loop.
    extra_inputs: str | None = None
    seed: int = 0
    timeout_seconds: float = 120.0


@dataclass
class MetricsConfig:
    count_unsafe: bool = True
    count_raw_pointers: bool = True
    count_clippy_warnings: bool = True


@dataclass
class EligibilityConfig:
    reject_unknown_pointers: bool = True
    reject_unresolved_aliasing: bool = True
    reject_unions: bool = True
    reject_function_pointers: bool = True
    reject_inline_asm: bool = True


@dataclass
class RepairConfig:
    enabled: bool = True
    max_iterations: int = 3
    forbid_unsafe: bool = True


@dataclass
class ReportingConfig:
    write_markdown: bool = True
    write_json: bool = True
    write_csv: bool = True


@dataclass
class SafeMapConfig:
    project: ProjectConfig = field(default_factory=ProjectConfig)
    translation: TranslationConfig = field(default_factory=TranslationConfig)
    llm: LLMConfig = field(default_factory=LLMConfig)
    validation: ValidationConfig = field(default_factory=ValidationConfig)
    metrics: MetricsConfig = field(default_factory=MetricsConfig)
    eligibility: EligibilityConfig = field(default_factory=EligibilityConfig)
    repair: RepairConfig = field(default_factory=RepairConfig)
    reporting: ReportingConfig = field(default_factory=ReportingConfig)


def _merge_dataclass(instance: Any, values: dict[str, Any]) -> Any:
    valid = {item.name for item in dataclasses.fields(instance)}
    for key, value in values.items():
        if key not in valid:
            raise ValueError(f"Unknown configuration key: {key}")
        current = getattr(instance, key)
        if dataclasses.is_dataclass(current) and isinstance(value, dict):
            _merge_dataclass(current, value)
        else:
            setattr(instance, key, value)
    return instance


def load_config(path: str | Path | None = None) -> SafeMapConfig:
    config = SafeMapConfig()
    raw: dict[str, Any] = {}
    if path:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        if not isinstance(raw, dict):
            raise ValueError("Configuration root must be a mapping")
        _merge_dataclass(config, raw)
    if os.getenv("SAFEMAP_MODEL"):
        config.llm.model = os.environ["SAFEMAP_MODEL"]
    if os.getenv("SAFEMAP_BASE_URL"):
        config.llm.base_url = os.environ["SAFEMAP_BASE_URL"]
    _normalize_aliases(config, raw)
    return config


def _normalize_aliases(config: SafeMapConfig, raw: dict[str, Any]) -> None:
    validation = config.validation
    if validation.cargo_check is not None:
        validation.run_cargo_check = validation.cargo_check
    if validation.cargo_test is not None:
        validation.run_tests = validation.cargo_test
    if validation.clippy is not None:
        validation.run_clippy = validation.clippy
    if validation.miri is not None:
        validation.run_miri = validation.miri
    if validation.differential_testing is not None:
        validation.run_differential_tests = validation.differential_testing
    if "repair" in raw:
        config.translation.max_repair_attempts = config.repair.max_iterations
