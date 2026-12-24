"""Unit-level safe-Rust synthesis with per-unit compile gating.

Each planned unit is synthesized in dependency order (callees first), either by
an exact deterministic rule or, when an LLM client is configured, by a
plan-guided request followed by compiler-feedback repair. A unit enters the
crate only after it passes the policy check and compiles together with the
units already admitted, so one failing function cannot fail the others.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from pathlib import Path

from ..artifacts import ArtifactStore
from ..llm.client import LLMClient, ProviderUnavailable
from ..llm.prompts import (
    BUNDLE_SYNTHESIS_TEMPLATE, BUNDLE_SYSTEM_PROMPT, SYNTHESIS_REPAIR_TEMPLATE, SYNTHESIS_SYSTEM_PROMPT,
    SYNTHESIS_TEMPLATE,
)
from ..llm.response_parser import (
    matching_brace, parse_function_response, parse_unit_response, reject_forbidden_constructs,
    top_level_functions,
)
from ..models import CAnalysis, FunctionInfo, JsonModel, MigrationPlan, StructInfo, TranslationUnit
from ..process import run_command
from ..repair.error_parser import parse_cargo_diagnostics
from .safe_synthesizer import detect_synthesis_rule, _synthesize_function
from .signature_generator import (
    projectable_struct_names,
    rust_identifier,
    struct_field_rust_type,
)

TYPE_UNIT_MARKER = "SAFEMAP TYPE UNIT"
ROLE_ORDER = ["constructor", "initializer", "observer", "borrower", "mutator", "destructor"]
CRATE_HEADER = "#![forbid(unsafe_code)]\n#![allow(non_snake_case, non_camel_case_types, dead_code)]\n"


@dataclass
class UnitOutcome(JsonModel):
    unit_id: str
    function: str
    status: str
    source: str = "none"
    attempts: int = 0
    reason: str | None = None
    rust_code: str | None = None
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    # Models that answered for this unit (more than one after a fallback).
    models: list[str] = field(default_factory=list)
    behavior_retries: int = 0
    samples: int = 0


@dataclass
class SynthesisContext:
    analysis: CAnalysis
    sources: dict[str, str]
    macros: dict[str, str] = field(default_factory=dict)
    enums: list[str] = field(default_factory=list)


def synthesize_units(
    analysis: CAnalysis,
    units: list[TranslationUnit],
    plans: list[MigrationPlan],
    output: Path,
    store: ArtifactStore,
    *,
    project_name: str,
    source_files: list[str],
    client: LLMClient | None = None,
    max_repair_attempts: int = 0,
    guided: bool = True,
    behavior_check=None,
    max_behavior_retries: int = 0,
    behavior_samples: int = 1,
    sample_temperature: float | None = None,
) -> list[UnitOutcome]:
    """`behavior_check(plan)` runs the unit against the crate as written and
    returns its UnitBehavior (or None); a "failed" result with a mismatch is
    sent back to the LLM, up to `max_behavior_retries` times. With
    `behavior_samples` > 1, further independent samples (at
    `sample_temperature`) are drawn until one passes that check; otherwise
    the sample with the fewest mismatches is kept."""
    functions = {item.name: item for item in analysis.functions}
    plan_by_unit = {plan.unit_id: plan for plan in plans}
    planned = [
        plan_by_unit[unit.unit_id] for unit in units
        if plan_by_unit[unit.unit_id].status == "planned"
    ]
    context = _load_context(analysis, source_files)
    handle_types = {name for plan in planned for name in plan.handle_types}
    prelude = render_struct_prelude(analysis.structs, planned, exclude=handle_types)
    _write_crate(output, project_name, prelude, [])
    accepted: dict[str, str] = {}
    outcomes: list[UnitOutcome] = []
    type_unit: dict | None = None
    plan_by_function = {plan.function: plan for plan in plans}
    for plan in order_plans(planned, plans):
        provided = _provided(accepted)
        if plan.bundled_helpers:
            # A helper already written by an earlier unit is called, not redefined.
            plan = replace(plan, bundled_helpers=[
                name for name in plan.bundled_helpers if _rust_name(name) not in provided
            ])
        function = functions[plan.function]
        outcome = UnitOutcome(plan.unit_id, plan.function, "no_candidate")
        if plan.handle_role:
            if type_unit is None:
                type_unit = _type_unit(
                    analysis, planned, context, client, store, output, project_name, prelude,
                    list(accepted.values()),
                )
                if type_unit["status"] == "admitted":
                    prelude = "\n\n".join(part for part in [prelude, type_unit["rust_code"]] if part)
            if type_unit["status"] != "admitted":
                outcome.status, outcome.reason = "type_unit_failed", type_unit["reason"]
                store.write_json(f"synthesis/{plan.unit_id}.json", outcome)
                outcomes.append(outcome)
                continue
        written = {member.function for member in plan.members} | set(plan.bundled_helpers)
        calls = set(plan.internal_calls) | {
            call for name in plan.bundled_helpers if name in plan_by_function
            for call in plan_by_function[name].internal_calls
        }
        missing = sorted(
            call for call in calls
            if call != plan.function and call not in written and _rust_name(call) not in provided
        )
        if missing:
            outcome.status = "dependency_missing"
            outcome.reason = "Untranslated internal dependency: " + ", ".join(missing)
            outcomes.append(outcome)
            continue
        candidates = []
        if (
            not plan.handle_role
            and not _is_bundle(plan)
            and plan.synthesis_support == "implemented_support"
            and detect_synthesis_rule(function, plan)
        ):
            code = _synthesize_function(function, plan)
            if code:
                candidates.append((f"rule:{plan.synthesis_rule}", code))
        for source, code in candidates:
            outcome.source = source
            outcome.attempts += 1
            error = _admit(output, project_name, prelude, accepted, plan, code)
            if error is None:
                outcome.status, outcome.rust_code = "compiled", code
                break
            outcome.status, outcome.reason = "compile_failed", error
        if outcome.status != "compiled" and client is not None:
            best = None  # (rank, code)
            for sample in range(max(1, behavior_samples)):
                tag = f"sample{sample}_" if sample else ""
                temperature = sample_temperature if sample else None
                outcome.samples = sample + 1
                _llm_synthesize(
                    outcome, function, plan, client, store, context, prelude,
                    accepted, functions, output, project_name,
                    max_repair_attempts, guided, tag=tag, temperature=temperature,
                )
                if outcome.status != "compiled":
                    continue
                if behavior_check is None:
                    best = (0.0, outcome.rust_code)
                    break
                verdict = _behavior_retries(
                    outcome, function, plan, client, store, context, prelude,
                    accepted, functions, output, project_name, guided,
                    behavior_check, max_behavior_retries, tag=tag, temperature=temperature,
                )
                if behavior_samples > 1 and verdict is None:
                    verdict = behavior_check(plan)  # the last retry was not checked yet
                rank = _rank(verdict)
                if best is None or rank < best[0]:
                    best = (rank, outcome.rust_code)
                if rank == 0.0 or (verdict is not None and verdict.status != "failed"):
                    # Passed, or a verdict about the C side (undefined behavior on
                    # most inputs, oracle timeout) that no other sample can change.
                    break
            if best is not None:
                outcome.status, outcome.rust_code, outcome.reason = "compiled", best[1], None
        if outcome.status == "compiled" and outcome.rust_code:
            accepted[plan.function] = outcome.rust_code
        store.write_json(f"synthesis/{plan.unit_id}.json", outcome)
        outcomes.append(outcome)
    _write_crate(output, project_name, prelude, list(accepted.values()))
    return outcomes


def order_plans(plans: list[MigrationPlan], everything: list[MigrationPlan] | None = None) -> list[MigrationPlan]:
    """Non-handle plans in their order, then handle plans by role (constructors
    first, destructors last); a handle callee is moved before its caller, so
    dependency order still holds when an observer calls a borrower. A call to
    any member of a recursive group waits for the group, and the callees of a
    unit's bundled helpers (looked up in `everything`, refused plans included)
    come before the unit."""
    rank = {role: index for index, role in enumerate(ROLE_ORDER)}
    plain = [plan for plan in plans if not plan.handle_role]
    handles = sorted(
        (plan for plan in plans if plan.handle_role),
        key=lambda plan: rank.get(plan.handle_role, len(rank)),
    )
    by_function = {}
    for plan in plans:
        by_function[plan.function] = plan
        for member in plan.members:
            by_function[member.function] = plan
    helpers = {plan.function: plan for plan in everything or []}
    ordered: list[MigrationPlan] = []
    seen: set[str] = set()

    def visit(plan: MigrationPlan) -> None:
        if plan.unit_id in seen:
            return
        seen.add(plan.unit_id)
        calls = list(plan.internal_calls) + [
            call for name in plan.bundled_helpers if name in helpers for call in helpers[name].internal_calls
        ]
        for call in calls:
            target = by_function.get(call)
            if target is not None and target.unit_id != plan.unit_id:
                visit(target)
        ordered.append(plan)

    for plan in [*plain, *handles]:
        visit(plan)
    return ordered


def build_type_unit_prompt(
    structs: list[StructInfo], plans: list[MigrationPlan], c_context: str, defined: list[str] = (),
) -> str:
    names = sorted({name for plan in plans for name in plan.handle_types})
    already = (
        "Already defined in the crate (use them, do not redefine): "
        + ", ".join(f"`{name}`" for name in defined) + "\n\n"
    ) if defined else ""
    signatures = "\n".join(
        f"{plan.target_signature};  // {plan.handle_role}"
        for plan in plans if plan.handle_role
    )
    return f"""{TYPE_UNIT_MARKER}

Define safe Rust types for the C structs {', '.join(f'`{name}`' for name in names)}.
Each Rust type must have exactly the C struct's name. The library builds these
values itself (constructors, initializers) and the functions below will be
translated one by one against your types, so choose a representation that
makes all of them natural: an enum for a tagged union, Vec/Box for owned
children, Option for nullable links, indices or Rc/Weak for back-references.
Fields need not mirror the C fields and need not be public, but no information
may be lost: if C stores a value that the functions can return or depend on,
such as an explicit length, keep it unless your type always gives exactly the
same value.

Rules: no `unsafe`, no raw pointers, no `extern`, std only. Return only Rust
items (structs, enums, derives, impls of std traits), no functions named like
the C functions, no prose.

{already}C definitions:
{c_context or '(none)'}

Planned Rust signatures that will use these types:
{signatures}
"""


def _type_unit(analysis, planned, context, client, store, output, project_name, prelude, items) -> dict:
    """Ask for the library's handle type definitions and admit them with
    `cargo check`, like a function (no signature check); a rejected answer is
    asked once more with the error, since every handle unit depends on it."""
    record = {"status": "failed", "rust_code": "", "reason": "no LLM client: handle types need a type unit"}
    if client is not None:
        handle_plans = [plan for plan in planned if plan.handle_role]
        defined = re.findall(r"^pub struct (\w+)", prelude, re.MULTILINE)
        prompt = build_type_unit_prompt(analysis.structs, handle_plans, _struct_definitions(context), defined)
        request, name = prompt, "type_unit"
        for attempt in (1, 2):
            store.write_text(f"prompts/{name}.txt", request)
            try:
                response = client.generate(request, SYNTHESIS_SYSTEM_PROMPT)
            except ProviderUnavailable:
                raise
            except Exception as error:
                record = {"status": "failed", "rust_code": "", "reason": f"llm_error: {error}", "attempts": attempt}
                break
            store.write_text(f"responses/{name}.txt", response.text)
            # The crate header already sets the allows; an inner attribute after the prelude won't compile.
            code = re.sub(r"(?m)^[ \t]*#!\[allow\([^\]]*\)\][ \t]*\n?", "", _strip_fence(response.text)).strip()
            try:
                # Comments may mention `unsafe`; cargo check enforces forbid(unsafe_code).
                reject_forbidden_constructs(re.sub(r"//[^\n]*|/\*.*?\*/", "", code, flags=re.DOTALL))
                error = _check_crate(output, project_name, "\n\n".join(p for p in [prelude, code] if p), items)
            except ValueError as rejection:
                error = f"Policy rejection: {rejection}"
            record = {"status": "admitted" if error is None else "failed",
                      "rust_code": code if error is None else "", "reason": error or "", "attempts": attempt}
            if error is None:
                break
            record["rejected_code"] = code
            request, name = (
                "Your previous answer was rejected. Fix it.\n\n" + prompt
                + "\n\nYour previous answer:\n" + code
                + "\n\nRejection reason (compiler errors or policy violations):\n" + error
                + "\n\nReply with the corrected Rust items only.\n"
            ), "type_unit_retry"
    _write_crate(output, project_name, prelude, items)
    store.write_json("synthesis/type_unit.json", record)
    return record


def _strip_fence(text: str) -> str:
    text = text.strip()
    fenced = re.fullmatch(r"```(?:rust)?\s*(.*?)\s*```", text, re.DOTALL)
    return fenced.group(1).strip() if fenced else text


def _struct_definitions(context: SynthesisContext) -> str:
    """Every struct/union definition and typedef in the C sources, verbatim."""
    found = []
    for text in context.sources.values():
        for match in re.finditer(r"(?:typedef\s+)?\b(?:struct|union)\s+\w*\s*\{", text):
            closing = matching_brace(text, match.end() - 1)
            if closing is None:
                continue
            end = text.find(";", closing)
            if end >= 0:
                found.append(text[match.start():end + 1])
        found.extend(re.findall(r"^typedef\s+(?:struct|union)\s+\w+\s+\w+\s*;", text, re.MULTILINE))
    return "\n\n".join(dict.fromkeys(found))


def _check_crate(output, project_name, prelude, items) -> str | None:
    _write_crate(output, project_name, prelude, items)
    check = run_command(["cargo", "check", "--message-format=json", "--quiet"], output, timeout=300)
    if check.status == "passed":
        return None
    diagnostics = parse_cargo_diagnostics(check.stdout)
    errors = [item.rendered or item.message for item in diagnostics if item.level == "error"]
    return "\n".join(errors) or check.stderr or "cargo check failed"


def _llm_synthesize(
    outcome: UnitOutcome,
    function: FunctionInfo,
    plan: MigrationPlan,
    client: LLMClient,
    store: ArtifactStore,
    context: SynthesisContext,
    prelude: str,
    accepted: dict[str, str],
    functions: dict[str, FunctionInfo],
    output: Path,
    project_name: str,
    max_repair_attempts: int,
    guided: bool,
    *,
    tag: str = "",
    temperature: float | None = None,
) -> None:
    outcome.source = "llm"
    sampling = {} if temperature is None else {"temperature": temperature}
    prompt = build_synthesis_prompt(
        function, plan, context, prelude, accepted, functions, guided=guided,
    )
    code: str | None = None
    for attempt in range(0, max_repair_attempts + 1):
        label = tag + ("synthesis" if attempt == 0 else f"repair_{attempt}")
        store.write_text(f"prompts/{plan.unit_id}_{label}.txt", prompt)
        try:
            response = client.generate(prompt, _system_prompt(plan), **sampling)
        except ProviderUnavailable:
            # Abort the run: an outage must not be scored as a method failure.
            raise
        except Exception as error:  # other provider errors are recorded
            outcome.status, outcome.reason = "llm_error", str(error)
            return
        outcome.llm_calls += 1
        if response.model and response.model not in outcome.models:
            outcome.models.append(response.model)
        outcome.input_tokens += response.input_tokens
        outcome.output_tokens += response.output_tokens
        outcome.attempts += 1
        store.write_text(f"responses/{plan.unit_id}_{label}.txt", response.text)
        try:
            code = _parse_candidate(plan, response.text)
            error = _admit(output, project_name, prelude, accepted, plan, code)
            status = "compile_failed"
        except ValueError as rejection:
            error, status = f"Policy rejection: {rejection}", "rejected_policy"
        if error is None:
            outcome.status, outcome.rust_code, outcome.reason = "compiled", code, None
            return
        outcome.status, outcome.reason = status, error
        prompt = SYNTHESIS_REPAIR_TEMPLATE.replace(
            "<<<ORIGINAL_PROMPT>>>", build_synthesis_prompt(
                function, plan, context, prelude, accepted, functions, guided=guided,
            ),
        ).replace("<<<PREVIOUS_RUST>>>", code or response.text).replace(
            "<<<ERRORS>>>", error[:6000],
        )


def _behavior_retries(
    outcome, function, plan, client, store, context, prelude, accepted,
    functions, output, project_name, guided, behavior_check, retries,
    *, tag="", temperature=None,
):
    """Send a differential counterexample back; keep the last compiling code.
    Returns the feedback verdict of the code kept, or None if not yet checked."""
    sampling = {} if temperature is None else {"temperature": temperature}
    behavior = None
    for retry in range(1, retries + 1):
        behavior = behavior_check(plan)
        if behavior is None or behavior.status != "failed" or not behavior.first_mismatch:
            return behavior
        error = feedback_for(plan, behavior)
        prompt = SYNTHESIS_REPAIR_TEMPLATE.replace(
            "<<<ORIGINAL_PROMPT>>>", build_synthesis_prompt(
                function, plan, context, prelude, accepted, functions, guided=guided,
            ),
        ).replace("<<<PREVIOUS_RUST>>>", outcome.rust_code).replace("<<<ERRORS>>>", error)
        label = f"{tag}behavior_{retry}"
        store.write_text(f"prompts/{plan.unit_id}_{label}.txt", prompt)
        try:
            response = client.generate(prompt, _system_prompt(plan), **sampling)
        except ProviderUnavailable:
            raise
        except Exception:  # keep the compiled candidate; final scoring decides
            return behavior
        outcome.llm_calls += 1
        outcome.behavior_retries += 1
        outcome.input_tokens += response.input_tokens
        outcome.output_tokens += response.output_tokens
        if response.model and response.model not in outcome.models:
            outcome.models.append(response.model)
        store.write_text(f"responses/{plan.unit_id}_{label}.txt", response.text)
        try:
            code = _parse_candidate(plan, response.text)
        except ValueError:
            code = None
        if code is None or _admit(output, project_name, prelude, accepted, plan, code) is not None:
            # Restore the crate with the last compiling candidate.
            _write_crate(output, project_name, prelude, [*accepted.values(), outcome.rust_code])
            return behavior
        outcome.rust_code = code
    return None if retries else behavior_check(plan)


def feedback_for(plan: MigrationPlan, behavior) -> str:
    """Behaviour feedback; for a recursive group, which member failed."""
    text = behavior_feedback(behavior)
    return f"In `{behavior.function}`: {text}" if plan.members else text


def behavior_feedback(behavior) -> str:
    """The counterexample sent back to the model (never an acceptance input)."""
    mismatch = behavior.first_mismatch
    if behavior.harness == "sequence":
        calls = "\n".join(f"  {line}" for line in mismatch["inputs"]["sequence"])
        return (
            "The function compiles but a call sequence through the library's functions "
            f"behaves differently from the C original ({behavior.mismatched} of "
            f"{behavior.defined_cases} sequences differ; this function is blamed).\n"
            f"Calls (hN names a handle):\n{calls}\n"
            f"C output:    {mismatch['c']}\n"
            f"Rust output: {mismatch['rust']}\n"
            "Each call prints @function then its result: + a handle was returned, "
            "NULL none, SKIP the call was skipped because its handle was NULL; "
            "PANIC means the program aborted."
        )
    return (
        f"The function compiles but behaves differently from the C original "
        f"({behavior.mismatched} of {behavior.defined_cases} test inputs differ).\n"
        f"Inputs: {json.dumps(mismatch['inputs'])}\n"
        f"C output:    {mismatch['c']}\n"
        f"Rust output: {mismatch['rust']}\n"
        "Outputs list the return value, then every value written through a "
        "mutable argument; PANIC means the C program aborted."
    )


def _rank(behavior) -> float:
    """0 passes the feedback check; failures by mismatch rate; unknown last."""
    if behavior is None:
        return 2.0
    if behavior.status == "passed":
        return 0.0
    if behavior.status == "failed" and behavior.defined_cases:
        return 1.0 + behavior.mismatched / behavior.defined_cases
    return 2.0


def _admit(
    output: Path,
    project_name: str,
    prelude: str,
    accepted: dict[str, str],
    plan: MigrationPlan,
    code: str,
) -> str | None:
    """Return None if the candidate is policy-clean and compiles, else why not."""
    if _is_bundle(plan):
        declared_items = _item_signatures(code)
        for name, target in _bundle_parts(plan)[0]:
            declared = declared_items.get(_rust_name(name), "(missing)")
            if _normalize(declared) != _normalize(target):
                return f"Signature mismatch for {name}. Required exactly:\n{target}\nGot:\n{declared}"
    else:
        declared = _signature_of(code)
        if _normalize(declared) != _normalize(plan.target_signature):
            return (
                "Signature mismatch. Required exactly:\n"
                f"{plan.target_signature}\nGot:\n{declared}"
            )
    _write_crate(output, project_name, prelude, [*accepted.values(), code])
    check = run_command(
        ["cargo", "check", "--message-format=json", "--quiet"],
        output,
        timeout=300,
    )
    if check.status == "passed":
        return None
    diagnostics = parse_cargo_diagnostics(check.stdout)
    errors = [item.rendered or item.message for item in diagnostics if item.level == "error"]
    _write_crate(output, project_name, prelude, list(accepted.values()))
    return "\n".join(errors) or check.stderr or "cargo check failed"


def _system_prompt(plan: MigrationPlan) -> str:
    return BUNDLE_SYSTEM_PROMPT if _is_bundle(plan) else SYNTHESIS_SYSTEM_PROMPT


def _is_bundle(plan: MigrationPlan) -> bool:
    """A recursive group, or a unit that must also write internal helpers."""
    return bool(plan.members or plan.bundled_helpers)


def _bundle_parts(plan: MigrationPlan) -> tuple[list[tuple[str, str]], list[str]]:
    """(C name, target signature) of the public functions; C names of the private ones."""
    if plan.members:
        public = [(m.function, m.target_signature) for m in plan.members if m.status == "planned"]
        private = [m.function for m in plan.members if m.status == "helper"]
    else:
        public, private = [(plan.function, plan.target_signature)], []
    return public, private + list(plan.bundled_helpers)


def _parse_candidate(plan: MigrationPlan, text: str) -> str:
    if not _is_bundle(plan):
        return parse_function_response(text, _rust_name(plan.function))
    public, private = _bundle_parts(plan)
    return parse_unit_response(text, [_rust_name(n) for n, _ in public], [_rust_name(n) for n in private])


def _item_signatures(code: str) -> dict[str, str]:
    """Rust name -> signature of each top-level function in `code`."""
    return {
        name: _signature_of(code[start:end])
        for name, _, start, end in top_level_functions(code) or []
    }


def _provided(accepted: dict[str, str]) -> dict[str, str]:
    """Every function the accepted code defines, public or private."""
    provided: dict[str, str] = {}
    for code in accepted.values():
        provided.update(_item_signatures(code))
    return provided


def _bundle_prompt(plan, context, prelude, provided, functions, *, guided: bool) -> str:
    public, private = _bundle_parts(plan)
    names = [name for name, _ in public] + private
    contexts: list[str] = []
    for name in names:
        text = c_context_for(functions[name], context)
        if text and text not in contexts:
            contexts.append(text)
    calls = sorted({call for name in names for call in functions[name].calls if call in functions} - set(names))
    callees = [provided[_rust_name(call)] + ";" for call in calls if _rust_name(call) in provided]
    facts = {
        name: {
            "pointer_facts": [item.to_dict() for item in functions[name].pointer_facts],
            "idioms": [item.to_dict() for item in functions[name].idioms],
            "calls": functions[name].calls,
        }
        for name in names
    }
    guidance = {
        "candidate_decision": plan.candidate_decision,
        "patterns": [item.to_dict() for item in plan.patterns],
        "type_migrations": plan.type_migrations,
        "constraints": plan.constraints,
    }
    helpers = (
        "   Also write these C functions as private Rust functions (`fn`, not `pub fn`),\n"
        "   with safe signatures of your choice; only the functions above call them: "
        + ", ".join(private) + "\n"
    ) if private else ""
    replacements = {
        "<<<TARGET_SIGNATURES>>>": "\n".join(f"   {signature}" for _, signature in public),
        "<<<PRIVATE_HELPERS>>>": helpers,
        "<<<C_FUNCTION>>>": "\n\n".join(functions[name].body for name in names),
        "<<<C_CONTEXT>>>": "\n".join(contexts) or "(none)",
        "<<<RUST_TYPES>>>": prelude or "(none)",
        "<<<RUST_CALLEES>>>": "\n".join(callees) or "(none)",
        "<<<ANALYSIS_FACTS>>>": json.dumps(facts, indent=2) if guided else "(withheld: unguided ablation)",
        "<<<MIGRATION_PLAN>>>": json.dumps(guidance, indent=2) if guided else "(withheld: unguided ablation)",
    }
    prompt = BUNDLE_SYNTHESIS_TEMPLATE
    for marker, value in replacements.items():
        prompt = prompt.replace(marker, value)
    return prompt


def _signature_of(code: str) -> str:
    head = code.split("{", 1)[0]
    return " ".join(head.split())


def _normalize(signature: str) -> str:
    # Lifetimes don't change how a function is called; elided ones sometimes can't compile.
    text = re.sub(r"'[A-Za-z_]\w*\s*,?", "", signature)
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"\s*([(),:<>&\[\];])\s*", r"\1", text).replace("<>", "")
    return text.replace("->()", "")


def _rust_name(name: str) -> str:
    return rust_identifier(name).removeprefix("r#")


def _write_crate(output: Path, project_name: str, prelude: str, items: list[str]) -> None:
    source = output / "src"
    source.mkdir(parents=True, exist_ok=True)
    (source / "lib.rs").write_text(
        CRATE_HEADER + "\n" + "\n\n".join(part for part in [prelude, *items] if part) + "\n",
        encoding="utf-8",
    )
    cargo = output / "Cargo.toml"
    if not cargo.exists():
        cargo.write_text(
            "[package]\n"
            f'name = "{_crate_name(project_name)}"\n'
            'version = "0.1.0"\n'
            'edition = "2021"\n\n'
            "[dependencies]\n",
            encoding="utf-8",
        )


def _crate_name(project_name: str) -> str:
    name = re.sub(r"\W", "_", project_name).lower()
    return name if name and not name[0].isdigit() else f"c_{name}"


def render_struct_prelude(
    structs: list[StructInfo], plans: list[MigrationPlan], exclude: set[str] | frozenset = frozenset(),
) -> str:
    """Render planned structs; pointer fields are projected out (see planner).
    Handle types (`exclude`) are defined by the type unit instead."""
    mappable = projectable_struct_names(structs) - set(exclude)
    signatures = " ".join(plan.target_signature for plan in plans)
    rendered = []
    for item in sorted(structs, key=lambda value: value.name):
        if item.name not in mappable or not re.search(rf"\b{re.escape(item.name)}\b", signatures):
            continue
        fields = "\n".join(
            f"    pub {rust_identifier(field['name'])}: {struct_field_rust_type(field['type'])},"
            for field in item.fields
            if struct_field_rust_type(field["type"]) is not None
        )
        omitted = [
            field["name"] for field in item.fields
            if struct_field_rust_type(field["type"]) is None
        ]
        if omitted:
            fields = f"    // scalar-field projection; omitted: {', '.join(omitted)}\n" + fields
        copy = "" if "Option<String>" in fields else " Copy,"
        rendered.append(
            f"#[derive(Clone,{copy} Debug, PartialEq)]\n"
            f"pub struct {item.name} {{\n{fields}\n}}"
        )
    return "\n\n".join(rendered)


def build_synthesis_prompt(
    function: FunctionInfo,
    plan: MigrationPlan,
    context: SynthesisContext,
    prelude: str,
    accepted: dict[str, str],
    functions: dict[str, FunctionInfo],
    *,
    guided: bool = True,
) -> str:
    provided = _provided(accepted)
    if _is_bundle(plan):
        return _bundle_prompt(plan, context, prelude, provided, functions, guided=guided)
    callees = [
        provided[_rust_name(call)] + ";"
        for call in plan.internal_calls
        if _rust_name(call) in provided and call != plan.function
    ]
    facts = {
        "pointer_facts": [item.to_dict() for item in function.pointer_facts],
        "idioms": [item.to_dict() for item in function.idioms],
        "calls": function.calls,
    }
    guidance = {
        "candidate_decision": plan.candidate_decision,
        "patterns": [item.to_dict() for item in plan.patterns],
        "type_migrations": plan.type_migrations,
        "constraints": plan.constraints,
    }
    replacements = {
        "<<<C_FUNCTION>>>": function.body,
        "<<<C_CONTEXT>>>": c_context_for(function, context) or "(none)",
        "<<<RUST_TYPES>>>": prelude or "(none)",
        "<<<RUST_CALLEES>>>": "\n".join(callees) or "(none)",
        "<<<ANALYSIS_FACTS>>>": (
            json.dumps(facts, indent=2) if guided else "(withheld: unguided ablation)"
        ),
        "<<<MIGRATION_PLAN>>>": (
            json.dumps(guidance, indent=2) if guided else "(withheld: unguided ablation)"
        ),
        "<<<TARGET_SIGNATURE>>>": plan.target_signature,
    }
    prompt = SYNTHESIS_TEMPLATE
    for marker, value in replacements.items():
        prompt = prompt.replace(marker, value)
    return prompt


def _load_context(analysis: CAnalysis, source_files: list[str]) -> SynthesisContext:
    sources: dict[str, str] = {}
    for name in source_files:
        path = Path(name)
        if path.is_file():
            sources[str(path)] = path.read_text(encoding="utf-8", errors="replace")
    context = SynthesisContext(analysis, sources)
    for text in sources.values():
        joined = re.sub(r"\\\n", " ", text)
        for match in re.finditer(r"^[ \t]*#[ \t]*define[ \t]+(\w+)(.*)$", joined, re.MULTILINE):
            context.macros.setdefault(match.group(1), f"#define {match.group(1)}{match.group(2)}".rstrip())
        for match in re.finditer(r"\b(?:typedef\s+)?enum\b[^{;]*\{[^}]*\}[^;]*;", text):
            context.enums.append(match.group(0))
    return context


def c_context_for(function: FunctionInfo, context: SynthesisContext) -> str:
    """Macros, enums, and const globals that the function body references."""
    identifiers = set(re.findall(r"\b[A-Za-z_]\w*\b", function.body))
    lines: list[str] = []
    seen: set[str] = set()
    frontier = sorted(identifiers)
    for _ in range(3):
        next_frontier = []
        for name in frontier:
            definition = context.macros.get(name)
            if definition and name not in seen and name != function.name:
                seen.add(name)
                lines.append(definition)
                next_frontier.extend(re.findall(r"\b[A-Za-z_]\w*\b", definition))
        frontier = next_frontier
    for enum in context.enums:
        if identifiers & set(re.findall(r"\b[A-Za-z_]\w*\b", enum)):
            lines.append(enum)
    for item in context.analysis.globals:
        if (item.mutable and item.written) or item.name not in identifiers:
            continue
        text = context.sources.get(item.file, "")
        declaration = _declaration_at(text, item.line)
        if declaration:
            lines.append(declaration)
    return "\n".join(lines)


def _declaration_at(text: str, line: int) -> str | None:
    lines = text.splitlines()
    if not 0 < line <= len(lines):
        return None
    collected = []
    for item in lines[line - 1:line + 199]:
        collected.append(item)
        if ";" in item:
            break
    return "\n".join(collected)
