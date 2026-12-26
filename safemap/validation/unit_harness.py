"""Per-unit differential testing against a sanitized C oracle.

Inputs are generated once (seeded) and embedded as literal tables in both a C
harness, which includes the original translation unit and runs under ASan and
UBSan, and a Rust harness linked against the generated crate. Each unit is
compared case by case. Inputs on which the C oracle triggers a sanitizer abort
have no defined C behavior; they are excluded and counted, and a unit needs a
minimum fraction of defined inputs to be accepted.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import signal
from dataclasses import dataclass, field
from pathlib import Path

from ..analysis.pointer_classifier import callback_signature, is_context_type, pointer_to_array_dims
from ..models import FunctionInfo, JsonModel, MigrationPlan, StructInfo
from ..process import run_command, run_parallel
from .coverage_guided import guide, measure
from .llm_inputs import inputs_for
from ..translation.signature_generator import (
    C_TO_RUST,
    QUALIFIERS,
    mappable_struct_names,
    projectable_struct_names,
    STRING_FIELD,
    rust_identifier,
    split_pointer,
    struct_field_rust_type,
)

GENERATOR = "safemap-unit-harness-v2"
MAX_ARRAY_ELEMENTS = 4096  # per argument: a thousand inputs of a 1 MB buffer fill the memory
# Below this edge coverage a passing unit is flagged as weakly validated.
WEAK_COVERAGE = 0.8
MIN_DEFINED_FRACTION = 0.5
SCALARS = {"i8", "u8", "i16", "u16", "i32", "u32", "i64", "u64", "usize", "f32", "f64", "bool"}
STRING_POOL = ["", "a", "ab", "abc", "A", "Z", "0", "123", "-4.5", "true", "null",
               "key=value", "a,b", "\"q\"", "x y", "[s]", "#c", ";", "\\", "\t", "\n"]
STRING_ALPHABET = "abcxyzABCXYZ0123456789 _-.,;=#[]\"\\\t\n"


@dataclass
class UnitBehavior(JsonModel):
    unit_id: str
    function: str
    status: str
    reason: str | None = None
    cases: int = 0
    defined_cases: int = 0
    undefined_cases: int = 0
    matched: int = 0
    mismatched: int = 0
    first_mismatch: dict | None = None
    generator: str = GENERATOR
    seed: int = 0
    edges: int = 0                 # SanitizerCoverage edges of the C function
    random_edges_covered: int = 0  # by the seeded random cases alone
    edges_covered: int = 0         # with the coverage-guided cases added
    guided_cases: int = 0
    llm_cases: int = 0             # frozen LLM-written inputs (validation.extra_inputs)
    weakly_validated: bool = False
    harness: str = "function"      # "sequence" for handle units (sequence_harness)
    sequences: int = 0             # compared (defined) sequences the unit ran in
    no_observable_output: bool = False  # a destructor: accepted on matching sequences alone
    caller_tested: list[str] = field(default_factory=list)  # group members (validation/members.py)


MUTABLE_STRING_CAPACITY = 4096


@dataclass
class _Slot:
    """One piece of the C/Rust interface and how the harness drives it."""
    name: str
    kind: str                # scalar | str | slice | array | grid | struct | length | out | callback | context
    rust: str = ""           # element/scalar/struct Rust type
    c_type: str = ""         # C element/scalar type for declarations
    mutable: bool = False
    nullable: bool = False
    by_ref: bool = False
    length: int | None = None
    struct: StructInfo | None = None
    in_rust: bool = True
    dims: list[int] = field(default_factory=list)  # grid: `T (*)[N][M]`
    # callback: C parameter types and their Rust types (None for void * context slots)
    callback: list[tuple[str, str | None]] = field(default_factory=list)


@dataclass
class _UnitSpec:
    plan: MigrationPlan
    function: FunctionInfo
    c_args: list[_Slot]
    rust_params: list[_Slot]
    returns: str
    outs: list[_Slot] = field(default_factory=list)
    values: list[dict] = field(default_factory=list)
    structs: dict[str, StructInfo] = field(default_factory=dict)
    constants: list[int] = field(default_factory=list)
    coverage: dict = field(default_factory=dict)
    llm_cases: int = 0


def validate_units(c_source: Path, rust_root: Path, work: Path, functions: list[FunctionInfo],
                   plans: list[MigrationPlan], structs: list[StructInfo], unit_ids: list[str],
                   **options) -> dict[str, UnitBehavior]:
    """With SAFEMAP_VALIDATION_CACHE set, verdicts are kept in that directory,
    keyed by everything that decides them (C source, the crate, plans, units,
    options and this package's code), so a restart skips work it has done.
    A cache hit writes no transcripts under `work`."""
    cache = os.environ.get("SAFEMAP_VALIDATION_CACHE")
    if not cache:
        return _validate_units(c_source, rust_root, work, functions, plans, structs, unit_ids, **options)
    digest = hashlib.sha256()
    for path in [Path(c_source), *sorted((Path(rust_root) / "src").rglob("*.rs")), Path(rust_root) / "Cargo.toml",
                 *sorted(Path(__file__).parent.glob("*.py"))]:
        if path.is_file():
            digest.update(str(path.name).encode() + b"\0" + path.read_bytes() + b"\0")
    # shortcut: include_dirs are keyed by name, not content; fine while the corpus is fixed per run.
    digest.update(json.dumps([[f.to_dict() for f in functions], [p.to_dict() for p in plans],
                              [s.to_dict() for s in structs], sorted(unit_ids), options],
                             sort_keys=True, default=str).encode())
    entry = Path(cache) / f"{digest.hexdigest()}.json"
    if entry.exists():
        return {key: UnitBehavior(**value) for key, value in json.loads(entry.read_text(encoding="utf-8")).items()}
    results = _validate_units(c_source, rust_root, work, functions, plans, structs, unit_ids, **options)
    entry.parent.mkdir(parents=True, exist_ok=True)
    tmp = entry.with_suffix(".tmp")
    tmp.write_text(json.dumps({key: value.to_dict() for key, value in results.items()}), encoding="utf-8")
    tmp.replace(entry)  # never a half-written entry
    return results


def _validate_units(
    c_source: Path,
    rust_root: Path,
    work: Path,
    functions: list[FunctionInfo],
    plans: list[MigrationPlan],
    structs: list[StructInfo],
    unit_ids: list[str],
    *,
    cases: int = 1000,
    seed: int = 0,
    include_dirs: list[str] | None = None,
    guided: bool = True,
    extra_inputs: dict | None = None,
) -> dict[str, UnitBehavior]:
    """`extra_inputs` (llm_inputs.load) adds frozen inputs after the guided
    ones; pass it for acceptance only, never for repair feedback. Units with a
    handle role are tested through call sequences (sequence_harness)."""
    from .sequence_harness import validate_sequences  # imports this module

    handle_units = {plan.unit_id for plan in plans if plan.handle_role and plan.unit_id in unit_ids}
    plain = [unit for unit in unit_ids if unit not in handle_units]
    specs, results = build_specs(c_source, functions, plans, structs, plain, cases=cases, seed=seed)
    work.mkdir(parents=True, exist_ok=True)
    results = _validate_specs(c_source, rust_root, work, specs, results, seed=seed,
                              include_dirs=include_dirs, guided=guided, extra_inputs=extra_inputs)
    if handle_units:
        results.update(validate_sequences(
            c_source, rust_root, work, functions, plans, structs, sorted(handle_units),
            cases=cases, seed=seed, include_dirs=include_dirs, guided=guided,
        ))
    return results


def build_specs(c_source: Path, functions, plans, structs, unit_ids, *, cases: int, seed: int):
    """Harness specs with their seeded random inputs, and the units that are
    not harnessable."""
    by_name = {item.name: item for item in functions}
    struct_by_name = {item.name: item for item in structs}
    mappable = projectable_struct_names(structs)
    macros = _macro_table(c_source)
    results: dict[str, UnitBehavior] = {}
    specs: list[_UnitSpec] = []
    for plan in plans:
        if plan.unit_id not in unit_ids:
            continue
        spec, reason = _spec(plan, by_name[plan.function], struct_by_name, mappable)
        if spec is None:
            results[plan.unit_id] = UnitBehavior(
                plan.unit_id, plan.function, "not_harnessable", reason, seed=seed,
            )
            continue
        rng = random.Random(f"{seed}:{plan.function}")
        spec.constants = _mined_constants(
            spec.function.body + "\n" + _referenced_macros(spec.function.body, macros)
        )
        # Without parameters every input is identical, so one case is the
        # whole input space (repeating a benchmark-style main only times out).
        count = cases if spec.function.parameters else 1
        spec.values = [_case_values(spec, rng) for _ in range(count)]
        specs.append(spec)
    return specs, results


def _validate_specs(c_source, rust_root, work, specs, results, *, seed, include_dirs, guided, extra_inputs):
    if guided and specs:
        guide(specs, c_source, work / "coverage", include_dirs or [], seed)
    if extra_inputs:
        _add_extra_inputs(specs, c_source, work / "coverage_llm", include_dirs or [], seed, extra_inputs)
    # Both harnesses address units by position, so they must hold the same
    # units: a unit dropped from the Rust side means rebuilding the C side.
    while True:
        c_binary, specs = _build_c(c_source, work, specs, results, include_dirs or [], seed)
        rust_binary, kept = _build_rust(rust_root, work, specs, results, seed)
        if len(kept) == len(specs):
            break
        specs = kept
    for behavior in run_parallel(
        lambda index, cwd: _compare(index, specs[index], c_binary, rust_binary, cwd, seed), len(specs), work,
    ):
        results[behavior.unit_id] = behavior
    return results


def _add_extra_inputs(specs, c_source, work, include_dirs, seed, extra) -> None:
    batches = [(s, inputs_for(s, c_source, extra, seed)) for s in specs]
    batches = [(s, v) for s, v in batches if v]
    measured = measure(batches, c_source, work, include_dirs, seed)
    for spec, values in batches:
        if spec.coverage:
            spec.coverage["per_case"] = spec.coverage["per_case"] + [e or set() for e in measured[id(spec)]]
        spec.values = spec.values + values
        spec.llm_cases = len(values)


# ---------------------------------------------------------------- planning

def _spec(plan, function, struct_by_name, mappable) -> tuple[_UnitSpec | None, str | None]:
    params, returns = _parse_signature(plan.target_signature)
    if params is None:
        return None, "Target signature could not be parsed"
    rust_by_name = {name: kind for name, kind in params}
    outputs = {
        fact.variable for fact in function.pointer_facts
        if fact.usage_kind == "output_parameter"
    }
    roles = {fact.variable: fact.usage_kind for fact in function.pointer_facts}
    c_args: list[_Slot] = []
    rust_slots: dict[str, _Slot] = {}
    outs: list[_Slot] = []
    slices: list[_Slot] = []
    for parameter in function.parameters:
        base, depth, _ = split_pointer(parameter.c_type)
        if parameter.array_length is not None and depth == 0:
            depth = 1
        name = rust_identifier(parameter.name)
        rust = rust_by_name.get(name)
        if roles.get(parameter.name) == "callback_context" and rust is None:
            c_args.append(_Slot(parameter.name, "context", in_rust=False))
            continue
        if roles.get(parameter.name) == "callback" and rust is not None:
            slot = _callback_slot(parameter, rust)
            if slot is None:
                return None, f"Callback `{parameter.name}` is not harnessable"
            rust_slots[name] = slot
            c_args.append(slot)
            continue
        if rust is None:
            if parameter.name in outputs and depth == 1:
                scalar = _c_scalar(base)
                if scalar is None:
                    return None, f"Moved output `{parameter.name}` is not scalar"
                slot = _Slot(parameter.name, "out", scalar, base, in_rust=False)
                outs.append(slot)
                c_args.append(slot)
                continue
            if depth == 0 and _c_scalar(base) not in (None, "bool", "f32", "f64"):
                c_args.append(_Slot(parameter.name, "length", _c_scalar(base), base, in_rust=False))
                continue
            return None, f"C parameter `{parameter.name}` has no Rust counterpart"
        array = pointer_to_array_dims(parameter.c_type)
        slot = (
            _grid_slot(parameter.name, rust, array)
            if array is not None
            else _slot_for(parameter.name, rust, base, struct_by_name, mappable)
        )
        if slot is None:
            return None, f"Parameter type `{rust}` is not harnessable"
        rust_slots[name] = slot
        if slot.kind == "slice":
            slices.append(slot)
        c_args.append(slot)
    if set(rust_slots) != set(rust_by_name):
        return None, "Rust parameters do not correspond to C parameters"
    if any(slot.kind == "length" for slot in c_args) and not slices:
        return None, "Length parameter without a slice"
    spec = _UnitSpec(
        plan, function, c_args, [rust_slots[name] for name, _ in params], returns, outs,
        structs={name: struct_by_name[name] for name in mappable if name in struct_by_name},
    )
    reason = _return_issue(spec, struct_by_name, mappable_struct_names(list(struct_by_name.values())))
    if reason is None and (count := max(map(_element_count, c_args), default=0)) > MAX_ARRAY_ELEMENTS:
        reason = f"An input holds a fixed array of {count} elements (limit {MAX_ARRAY_ELEMENTS})"
    return (None, reason) if reason else (spec, None)


def _element_count(slot: _Slot) -> int:
    """Array elements that every input of this slot spells out."""
    if slot.kind == "array":
        return slot.length or 0
    if slot.kind == "grid":
        return math.prod(slot.dims)
    if slot.kind == "struct":
        arrays = (re.fullmatch(r"\[\w+; (\d+)\]", struct_field_rust_type(item["type"]) or "")
                  for item in _scalar_fields(slot.struct))
        return sum(int(match[1]) for match in arrays if match)
    return 0


def _parse_signature(signature: str):
    head = re.match(r"\s*pub fn\s+(?:r#)?\w+\s*\(", signature)
    if not head:
        return None, None
    depth, index = 1, head.end()
    while index < len(signature) and depth:
        depth += {"(": 1, ")": -1}.get(signature[index], 0)
        index += 1
    if depth:
        return None, None
    inner = signature[head.end():index - 1]
    tail = signature[index:].strip()
    returns = tail.removeprefix("->").strip() if tail.startswith("->") else "()"
    params = []
    depth, current = 0, ""
    for char in inner:
        if char in "<([":
            depth += 1
        elif char in ">)]":
            depth -= 1
        if char == "," and depth == 0:
            params.append(current)
            current = ""
        else:
            current += char
    if current.strip():
        params.append(current)
    parsed = []
    for item in params:
        name, _, kind = item.partition(":")
        parsed.append((name.strip(), " ".join(kind.split())))
    return parsed, returns or "()"


def _slot_for(name, rust, c_base, struct_by_name, mappable) -> _Slot | None:
    nullable = False
    inner = re.fullmatch(r"Option<(.+)>", rust)
    if inner:
        nullable, rust = True, inner.group(1)
    if rust == "&str":
        return _Slot(name, "str", "str", "char", nullable=nullable)
    if rust == "&mut String" and not nullable:
        return _Slot(name, "str", "str", "char", mutable=True)
    if rust == "&mut &str" and not nullable:
        # A read cursor (`const char **`): the harness reports how far it moved.
        # shortcut: a C cursor left inside a multi-byte UTF-8 character has no `&str`
        # equivalent, so such a unit fails (never passes); use `&mut &[u8]` if that shows up.
        return _Slot(name, "str", "str", "char", by_ref=True)
    slice = re.fullmatch(r"&(mut )?\[(\w+)\]", rust)
    if slice and slice.group(2) in SCALARS and not nullable:
        return _Slot(name, "slice", slice.group(2), _c_decl_base(c_base, slice.group(2)),
                     mutable=bool(slice.group(1)))
    array = re.fullmatch(r"&(mut )?\[(\w+); (\d+)\]", rust)
    if array and array.group(2) in SCALARS and not nullable:
        return _Slot(name, "array", array.group(2), _c_decl_base(c_base, array.group(2)),
                     mutable=bool(array.group(1)), length=int(array.group(3)))
    reference = re.fullmatch(r"&(mut )?(\w+)", rust)
    by_ref, mutable, type_name = False, False, rust
    if reference:
        by_ref, mutable, type_name = True, bool(reference.group(1)), reference.group(2)
    elif nullable:
        return None
    if type_name in SCALARS:
        return _Slot(name, "scalar", type_name, c_base, mutable, nullable, by_ref)
    if type_name in mappable and type_name in struct_by_name:
        return _Slot(name, "struct", type_name, f"struct {type_name}", mutable, nullable,
                     by_ref, struct=struct_by_name[type_name])
    return None


def _callback_slot(parameter, rust: str) -> _Slot | None:
    """`&mut dyn FnMut(i8, u64) -> i32`: the harness passes a recording callback."""
    parsed = callback_signature(parameter.c_type)
    match = re.fullmatch(r"&mut dyn FnMut\((.*)\)(?: -> (\w+))?", rust)
    if parsed is None or match is None:
        return None
    rust_args = [item.strip() for item in match.group(1).split(",") if item.strip()]
    slots, remaining = [], list(rust_args)
    for c_type in parsed[1]:
        if is_context_type(c_type):
            slots.append((c_type, None))
        elif remaining and remaining[0] in SCALARS:
            slots.append((c_type, remaining.pop(0)))
        else:
            return None
    returns = match.group(2) or "()"
    if remaining or (returns != "()" and returns not in SCALARS):
        return None
    return _Slot(parameter.name, "callback", returns, parsed[0], callback=slots)


def _c_callback(index: int, slot: _Slot) -> str:
    """Records each call (` @` and its arguments); returns the call count."""
    fn, counter = f"sm_cb_{index}_{slot.name}", f"sm_cbn_{index}_{slot.name}"
    params = ", ".join(f"{c_type} sm_a{j}" for j, (c_type, _) in enumerate(slot.callback)) or "void"
    prints = " ".join(_c_print(f"sm_a{j}", rust) for j, (_, rust) in enumerate(slot.callback) if rust)
    if slot.rust == "()":
        result = f"{counter}++;"
    elif slot.rust == "bool":
        result = f"return (++{counter}) % 2;"
    else:
        result = f"return ({slot.c_type})(++{counter});"
    return f"static long long {counter};\nstatic {slot.c_type} {fn}({params}) {{ printf(\" @\"); {prints} {result} }}"


def _rust_callback(slot: _Slot) -> str:
    var, counter = f"sm_p_{slot.name}", f"sm_n_{slot.name}"
    args = [(f"sm_a{j}", rust) for j, (_, rust) in enumerate(slot.callback) if rust]
    params = ", ".join(f"{name}: {rust}" for name, rust in args)
    prints = " ".join(_rust_print(name, rust) for name, rust in args)
    if slot.rust == "()":
        result, tail = f"{counter} += 1;", ""
    elif slot.rust == "bool":
        result, tail = f"{counter} += 1; {counter} % 2 == 1", " -> bool"
    else:
        result, tail = f"{counter} += 1; {counter} as {slot.rust}", f" -> {slot.rust}"
    return (f"let mut {counter}: i64 = 0; let mut {var} = |{params}|{tail} "
            f"{{ o.push_str(\" @\"); {prints} {result} }};")


def _grid_slot(name, rust, array) -> _Slot | None:
    """A pointer to a whole fixed-size array, e.g. `&mut [[u8; 4]; 4]`."""
    match = re.fullmatch(r"&(mut )?\[+(\w+)(?:; \d+\])+", rust)
    if not match or match.group(2) not in SCALARS:
        return None
    return _Slot(name, "grid", match.group(2), array[0],
                 mutable=bool(match.group(1)), dims=array[1])


def _grid_value(dims, rust, rng, constants):
    if not dims:
        return _scalar_value(rust, rng, constants)
    return [_grid_value(dims[1:], rust, rng, constants) for _ in range(dims[0])]


def _flat(value):
    return [leaf for item in value for leaf in _flat(item)] if isinstance(value, list) else [value]


def _return_issue(spec: _UnitSpec, struct_by_name, mappable) -> str | None:
    returns = spec.returns
    result = re.fullmatch(r"Result<(.+), i32>", returns)
    if result:
        if spec.function.return_type.strip() not in {"int", "long", "short", "signed char"}:
            return "Result return over a non-integer C return"
        inner = result.group(1)
        if not spec.outs:
            return None if inner in SCALARS else f"Result payload `{inner}` is not harnessable"
        return None
    if returns.startswith("(") and returns != "()":
        return None
    if returns in SCALARS or returns in {"()", "Option<String>"}:
        return None
    box = re.fullmatch(r"Box<(\w+)>", returns)
    if box and (box.group(1) in SCALARS or box.group(1) in mappable):
        return None
    if returns in mappable:
        return None
    return f"Return type `{returns}` is not harnessable"


def _scalar_fields(struct: StructInfo) -> list[dict]:
    return [item for item in struct.fields if struct_field_rust_type(item["type"]) is not None]


def _c_scalar(base: str) -> str | None:
    base = " ".join(QUALIFIERS.sub(" ", base).split())
    if base.startswith("enum "):
        return "i32"
    mapped = C_TO_RUST.get(base)
    return mapped if mapped in SCALARS else None


def _c_decl_base(c_base: str, rust: str) -> str:
    return c_base if c_base and c_base != "void" else rust


# ---------------------------------------------------------------- inputs

def _case_values(spec: _UnitSpec, rng: random.Random) -> dict:
    values: dict = {}
    slice_length = rng.choice([0, 1, 2, 3, 4, 5, 8, 12]) if rng.random() < 0.9 else rng.randint(0, 24)
    for slot in spec.c_args:
        if slot.kind == "length":
            values[slot.name] = slice_length
        elif slot.kind == "out":
            values[slot.name] = 0
        elif slot.nullable and rng.random() < 0.2:
            values[slot.name] = None
        elif slot.kind == "scalar":
            values[slot.name] = _scalar_value(slot.rust, rng, spec.constants)
        elif slot.kind == "str":
            values[slot.name] = _string_value(rng)
        elif slot.kind in {"slice", "array"}:
            count = slot.length if slot.kind == "array" else max(slice_length, 1 if slot.mutable else 0)
            if slot.kind == "array" and slot.rust in {"u8", "i8"} and rng.random() < 0.5:
                # Every byte, not text padded with zeros: a short string leaves
                # the tail of a key or block always 0.
                low = -128 if slot.rust == "i8" else 0
                values[slot.name] = [rng.randint(low, low + 255) for _ in range(count)]
            elif slot.rust in {"u8", "i8"} and not slot.mutable:
                text = _string_value(rng).encode()[: count or None]
                values[slot.name] = list(text) if slot.kind == "slice" else (list(text) + [0] * count)[:count]
            elif slot.rust in {"u8", "i8"}:
                values[slot.name] = [rng.choice([0x2a, 0x41, 0x7a, 0x00]) for _ in range(count)]
            else:
                values[slot.name] = [_scalar_value(slot.rust, rng, spec.constants) for _ in range(count)]
        elif slot.kind == "grid":
            values[slot.name] = _grid_value(slot.dims, slot.rust, rng, spec.constants)
        elif slot.kind == "struct":
            values[slot.name] = {
                item["name"]: _field_value(item["type"], rng, spec.constants)
                for item in _scalar_fields(slot.struct)
            }
    _share_equal_values(spec, values, rng)
    _sync_lengths(spec, values)
    return values


def _sync_lengths(spec: _UnitSpec, values: dict) -> None:
    """All consumed lengths describe the slices actually passed."""
    for slot in spec.c_args:
        if slot.kind == "slice" and values.get(slot.name) is not None:
            for other in spec.c_args:
                if other.kind == "length":
                    values[other.name] = len(values[slot.name])
            break


def _mined_constants(body: str) -> list[int]:
    """Integer literals in the C body and their neighbours (boundary inputs)."""
    found = set()
    # Character and string literals hold text, not numbers ("0123456789").
    code = re.sub(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'', " ", body)
    for match in re.finditer(r"(?<![\w.])(0[xX][0-9a-fA-F]+|\d+)(?![\w.])", code):
        text = match.group(1)
        if text[:2] in {"0x", "0X"}:
            value = int(text, 16)
        elif len(text) > 1 and text[0] == "0":
            if not re.fullmatch(r"[0-7]+", text):
                continue  # not a valid C literal
            value = int(text, 8)
        else:
            value = int(text)
        if value <= 1 << 20:
            found.update({value - 1, value, value + 1, -value})
    return sorted(found)


def _macro_table(c_source: Path) -> dict[str, str]:
    """Object-like macro bodies from the source file and its sibling headers."""
    table: dict[str, str] = {}
    for path in [c_source, *sorted(c_source.parent.glob("*.h"))]:
        text = re.sub(r"\\\n", " ", path.read_text(encoding="utf-8", errors="replace"))
        for match in re.finditer(r"^[ \t]*#[ \t]*define[ \t]+(\w+)[ \t]+(.+)$", text, re.MULTILINE):
            table.setdefault(match.group(1), match.group(2))
    return table


def _referenced_macros(body: str, macros: dict[str, str]) -> str:
    """Bodies of macros the function uses (two levels), for constant mining."""
    seen, frontier, parts = set(), set(re.findall(r"\b[A-Za-z_]\w*\b", body)), []
    for _ in range(2):
        found = set()
        for name in frontier - seen:
            seen.add(name)
            if name in macros:
                parts.append(macros[name])
                found.update(re.findall(r"\b[A-Za-z_]\w*\b", macros[name]))
        frontier = found
    text = "\n".join(parts)
    # (1 << 3) style flag macros: include the shifted value itself.
    for left, right in re.findall(r"\b(\d+)\s*<<\s*(\d+)\b", text):
        if int(right) < 31:
            text += f"\n{int(left) << int(right)}"
    return text


def _scalar_value(rust: str, rng: random.Random, constants: list[int] | None = None):
    if constants and rust not in {"bool", "f32", "f64"} and rng.random() < 0.25:
        low, high = _integer_range(rust)
        usable = [item for item in constants if low <= item <= high]
        if usable:
            return rng.choice(usable)
    if rust == "bool":
        return rng.random() < 0.5
    if rust in {"f32", "f64"}:
        if rng.random() < 0.3:
            return rng.choice([0.0, -0.0, 1.0, -1.0, 0.5, 2.5, -3.25, 100.0, 1e-3])
        return round(rng.uniform(-1000, 1000), 3)
    if rust in {"u8", "i8"}:
        low, high = (0, 255) if rust == "u8" else (-128, 127)
        if rng.random() < 0.6:
            return rng.choice([ord(c) for c in "aAzZ09 ,;=\"#\n\t\\"])
        return rng.randint(low, high)
    if rust.startswith("u") or rust == "usize":
        return rng.choice([0, 1, 2]) if rng.random() < 0.3 else rng.randint(0, 64)
    return rng.choice([0, 1, -1]) if rng.random() < 0.3 else rng.randint(-100, 100)


def _integer_range(rust: str) -> tuple[int, int]:
    bits = {"i8": 8, "u8": 8, "i16": 16, "u16": 16, "i32": 32, "u32": 32}.get(rust, 64)
    if rust.startswith("u") or rust == "usize":
        return 0, min(2 ** bits - 1, 1 << 20)
    return -(2 ** (bits - 1)), 2 ** (bits - 1) - 1


def _string_value(rng: random.Random) -> str:
    if rng.random() < 0.4:
        return rng.choice(STRING_POOL)
    return "".join(rng.choice(STRING_ALPHABET) for _ in range(rng.randint(0, 12)))


def _field_value(c_type: str, rng: random.Random, constants: list[int] | None = None):
    rust = struct_field_rust_type(c_type)
    if rust == STRING_FIELD:
        return None if rng.random() < 0.2 else _string_value(rng)
    array = re.fullmatch(r"\[(\w+); (\d+)\]", rust or "")
    if array:
        return [_scalar_value(array.group(1), rng, constants) for _ in range(int(array.group(2)))]
    return _scalar_value(rust, rng, constants)


def _share_equal_values(spec: _UnitSpec, values: dict, rng: random.Random) -> None:
    """Sometimes give same-typed inputs equal values (equal strings, equal
    scalars): random generation alone almost never reaches those paths."""
    groups: dict[tuple, list[_Slot]] = {}
    for slot in spec.c_args:
        if slot.kind in {"scalar", "str", "slice", "array"} and not slot.mutable:
            groups.setdefault((slot.kind, slot.rust, slot.length), []).append(slot)
    for slots in groups.values():
        if len(slots) > 1 and rng.random() < 0.2:
            source = values.get(slots[0].name)
            for slot in slots[1:]:
                if source is None or not slot.nullable or rng.random() < 0.8:
                    values[slot.name] = list(source) if isinstance(source, list) else source


# ---------------------------------------------------------------- literals

def _c_literal(value, rust: str) -> str:
    if rust == "bool":
        return "1" if value else "0"
    if rust in {"f32", "f64"}:
        text = repr(float(value))
        text = "-0.0" if text == "-0.0" else text
        return text + ("f" if rust == "f32" else "")
    if rust in {"u64", "usize"}:
        return f"{value}ULL"
    if rust == "i64":
        return f"{value}LL"
    return str(value)


def _rust_literal(value, rust: str) -> str:
    if rust == "bool":
        return "true" if value else "false"
    if rust in {"f32", "f64"}:
        text = repr(float(value))
        return f"{text}_{rust}"
    return f"{value}_{rust}" if value >= 0 else f"({value}_{rust})"


def _c_string(value: str | bytes) -> str:
    data = value.encode() if isinstance(value, str) else bytes(value)
    return '"' + "".join(
        chr(b) if 32 <= b < 127 and chr(b) not in '"\\?' else f"\\{b:03o}" for b in data
    ) + '"'


def _rust_string(value: str) -> str:
    return '"' + "".join(
        c if 32 <= ord(c) < 127 and c not in '"\\' else f"\\u{{{ord(c):x}}}" for c in value
    ) + '"'


# ---------------------------------------------------------------- C harness

C_PRELUDE = r"""
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
#include <stdint.h>
#include <math.h>
static void sm_i(long long v) { printf(" %lld", v); }
static void sm_u(unsigned long long v) { printf(" %llu", v); }
static void sm_f64(double v) { if (v != v) { printf(" nan"); } else { uint64_t b; memcpy(&b, &v, 8); printf(" %016llx", (unsigned long long)b); } }
static void sm_f32(float v) { if (v != v) { printf(" nan"); } else { uint32_t b; memcpy(&b, &v, 4); printf(" %08x", (unsigned)b); } }
static void sm_s(const char *s) { if (!s) { printf(" NULL"); return; } printf(" \""); for (const unsigned char *p = (const unsigned char *)s; *p; p++) { if (*p >= 32 && *p < 127 && *p != '"' && *p != '\\') putchar(*p); else printf("\\x%02x", *p); } printf("\""); }
__attribute__((weak)) void sm_cov_case(int k);
static void sm_end(int k) { if (sm_cov_case) sm_cov_case(k); printf(" |%d\n", k); fflush(stdout); }
"""


def _c_print(expr: str, rust: str) -> str:
    if rust == "bool":
        return f"sm_i(({expr}) != 0);"
    if rust == "f64":
        return f"sm_f64({expr});"
    if rust == "f32":
        return f"sm_f32({expr});"
    if rust == "i8":
        return f"sm_i((signed char)({expr}));"
    if rust == "u8":
        return f"sm_u((unsigned char)({expr}));"
    if rust.startswith("u") or rust == "usize":
        return f"sm_u({expr});"
    return f"sm_i({expr});"


def _c_struct_print(expr: str, struct: StructInfo) -> list[str]:
    lines = []
    for item in _scalar_fields(struct):
        rust = struct_field_rust_type(item["type"])
        array = re.fullmatch(r"\[(\w+); (\d+)\]", rust)
        if array:
            lines.append(
                f"for (int sm_j = 0; sm_j < {array.group(2)}; sm_j++) "
                + _c_print(f"{expr}.{item['name']}[sm_j]", array.group(1))
            )
        elif rust == STRING_FIELD:
            lines.append(f"sm_s({expr}.{item['name']});")
        else:
            lines.append(_c_print(f"{expr}.{item['name']}", rust))
    return lines


def _c_unit(index: int, spec: _UnitSpec) -> str:
    # The harness defines its own main; the original was renamed at #include.
    fn = "sm_original_main" if spec.function.name == "main" else spec.function.name
    lines = [_c_callback(index, slot) for slot in spec.c_args if slot.kind == "callback"]
    lines += [f"static void sm_unit_{index}(int k) {{", "    switch (k) {"]
    for k, values in enumerate(spec.values):
        body, args, after = [], [], []
        for slot in spec.c_args:
            value = values.get(slot.name)
            var = f"sm_p_{slot.name}"  # never collides with sm_r, sm_v, sm_e
            if slot.kind == "length":
                args.append(_c_literal(value, slot.rust))
            elif slot.kind == "context":
                args.append("NULL")  # only ever handed to the recording callback
            elif slot.kind == "callback":
                body.append(f"sm_cbn_{index}_{slot.name} = 0;")
                args.append(f"sm_cb_{index}_{slot.name}")
            elif slot.kind == "out":
                body.append(f"{slot.c_type} {var} = 0;")
                args.append(f"&{var}")
            elif value is None:
                args.append("NULL")
                if slot.mutable or slot.kind == "struct":
                    after.append('printf(" -");')
            elif slot.kind == "str" and slot.mutable:
                # A `char *` the unit edits in place: the C caller's buffer has
                # room to grow (MUTABLE_STRING_CAPACITY); writing past it is UB.
                body.append(f"char *{var} = calloc({max(MUTABLE_STRING_CAPACITY, len(value.encode()) + 1)}, 1);")
                body.append(f"memcpy({var}, {_c_string(value)}, sizeof {_c_string(value)});")
                args.append(var)
                after.append(f"sm_s({var}); free({var});")
            elif slot.kind == "str" and slot.by_ref:
                body.append(f"char {var}[] = {_c_string(value)};")
                body.append(f"const char *{var}_c = {var};")
                args.append(f"&{var}_c")
                after.append(f"sm_i((long long)({var}_c - {var}));")
            elif slot.kind == "str":
                # A distinct array per argument: merged literals would alias.
                body.append(f"char {var}[] = {_c_string(value)};")
                args.append(var)
            elif slot.kind == "scalar":
                if slot.by_ref:
                    body.append(f"{slot.c_type} {var} = {_c_literal(value, slot.rust)};")
                    args.append(f"&{var}")
                    if slot.mutable:
                        after.append(_c_print(var, slot.rust))
                else:
                    args.append(_c_literal(value, slot.rust))
            elif slot.kind in {"slice", "array"}:
                # Exact-size heap buffer: ASan reports any read past the end
                # (including on an empty slice) as undefined behavior.
                body.append(f"{slot.c_type} *{var} = malloc(sizeof *{var} * {len(value)});")
                body.extend(f"{var}[{j}] = {_c_literal(item, slot.rust)};" for j, item in enumerate(value))
                args.append(var)
                if slot.mutable:
                    after.append(
                        f"for (int sm_j = 0; sm_j < {len(value)}; sm_j++) "
                        + _c_print(f"{var}[sm_j]", slot.rust)
                    )
                after.append(f"free({var});")
            elif slot.kind == "grid":
                def c_literal(item):
                    if isinstance(item, list):
                        return "{" + ", ".join(c_literal(entry) for entry in item) + "}"
                    return _c_literal(item, slot.rust)
                dims = "".join(f"[{size}]" for size in slot.dims)
                body.append(f"{slot.c_type} {var}{dims} = {c_literal(value)};")
                args.append(f"&{var}")
                if slot.mutable:
                    count = len(_flat(value))
                    after.append(
                        f"for (int sm_j = 0; sm_j < {count}; sm_j++) "
                        + _c_print(f"(({slot.c_type} *){var})[sm_j]", slot.rust)
                    )
            elif slot.kind == "struct":
                body.append(f"struct {slot.rust} {var};")
                body.append(f"memset(&{var}, 0, sizeof {var});")
                for item in _scalar_fields(slot.struct):
                    field_value = value[item["name"]]
                    rust = struct_field_rust_type(item["type"])
                    if rust == STRING_FIELD:
                        if field_value is None:
                            body.append(f"{var}.{item['name']} = NULL;")
                        else:
                            # Its own writable array: the unit may write through it.
                            body.append(f"char {var}_{item['name']}[] = {_c_string(field_value)};")
                            body.append(f"{var}.{item['name']} = {var}_{item['name']};")
                    elif isinstance(field_value, list):
                        element = rust.split(";")[0].strip("[ ")
                        # One constant table, not a statement per element: with a thousand
                        # cases, tiny-AES-c's 192-byte key took clang more than 8 GB.
                        if field_value:
                            field, table = f"{var}.{item['name']}", f"{var}_{item['name']}"
                            entries = ", ".join(_c_literal(entry, element) for entry in field_value)
                            body.append(f"static const __typeof__({field}[0]) {table}[] = {{{entries}}};")
                            body.append(f"memcpy({field}, {table}, sizeof {table});")
                    else:
                        body.append(f"{var}.{item['name']} = {_c_literal(field_value, rust)};")
                args.append(f"&{var}" if slot.by_ref else var)
                if slot.mutable:
                    after.extend(_c_struct_print(var, slot.struct))
        call = f"{fn}({', '.join(args)})"
        body.extend(_c_return(spec, call))
        body.extend(after)
        lines.append(f"    case {k}: {{ " + " ".join(body) + f" sm_end({k}); break; }}")
    lines += ["    }", "}"]
    return "\n".join(lines)


def _c_return(spec: _UnitSpec, call: str) -> list[str]:
    returns = spec.returns
    c_return = spec.function.return_type
    outs = [_c_print(f"sm_p_{slot.name}", slot.rust) for slot in spec.outs]
    if returns == "()" or (c_return.strip() == "void" and spec.outs):
        return [f"{call};", *outs]
    if returns.startswith("Result<"):
        if spec.outs:
            return [f"int sm_r = (int){call};",
                    "if (sm_r == 0) { printf(\" ok\"); " + " ".join(outs) + " } else { printf(\" err\"); sm_i(sm_r); }"]
        return [f"long long sm_r = {call};", "sm_i(sm_r);"]
    if returns.startswith("("):
        first = _split_tuple(returns)[0] if c_return.strip() != "void" else None
        lines = [f"{c_return} sm_r = {call};", _c_print("sm_r", first)] if first else [f"{call};"]
        return [*lines, *outs]
    if returns == "Option<String>":
        return [f"sm_s((const char *){call});"]
    box = re.fullmatch(r"Box<(\w+)>", returns)
    if box:
        inner = box.group(1)
        if inner in SCALARS:
            return [f"{c_return} sm_r = {call};", "if (!sm_r) { printf(\" NULL\"); } else { " + _c_print("*sm_r", inner) + " }"]
        struct = _struct_of(spec, inner)
        return [f"{c_return} sm_r = {call};", "if (!sm_r) { printf(\" NULL\"); } else { "
                + " ".join(_c_struct_print("(*sm_r)", struct)) + " }"]
    if returns in SCALARS:
        return [f"{c_return} sm_r = {call};", _c_print("sm_r", returns)]
    struct = _struct_of(spec, returns)
    return [f"struct {returns} sm_r = {call};", *_c_struct_print("sm_r", struct)]


def _struct_of(spec: _UnitSpec, name: str) -> StructInfo:
    return spec.structs[name]


def _split_tuple(text: str) -> list[str]:
    return [item.strip() for item in text.strip("()").split(",") if item.strip()]


def _c_main(specs: list[_UnitSpec]) -> str:
    cases = "\n".join(
        f"    if (u == {i}) {{ for (int k = start; k < {len(spec.values)}; k++) sm_unit_{i}(k); return 0; }}"
        for i, spec in enumerate(specs)
    )
    return (
        "int main(int argc, char **argv) {\n"
        "    if (argc < 3) return 2;\n"
        "    int u = atoi(argv[1]); int start = atoi(argv[2]);\n"
        f"{cases}\n    return 3;\n}}\n"
    )


def _write_stubs(work: Path, names: set[str]) -> Path:
    path = work / "c_stubs.c"
    path.write_text(
        "#include <stdio.h>\n#include <stdlib.h>\n" + "".join(
            f'void {name}(void) {{ fprintf(stderr, "runtime error: '
            f'program hook {name} is not defined\\n"); abort(); }}\n'
            for name in sorted(names)
        ),
        encoding="utf-8",
    )
    return path


def _build_c(c_source, work, specs, results, include_dirs, seed, extra_flags=(), extra_sources=()):
    # Libraries such as printf leave a hook (`_putchar`) for the program to
    # define. Missing symbols get stubs in a separate file that report a
    # runtime error and abort: inputs that reach one count as undefined
    # behavior, and units that never call one are tested normally.
    stubs: set[str] = set()
    while True:
        include = str(c_source.resolve()).replace("\\", "\\\\").replace('"', '\\"')
        parts = [C_PRELUDE, "#define main sm_original_main", f'#include "{include}"', "#undef main"]
        ranges = []
        for index, spec in enumerate(specs):
            start = sum(part.count("\n") + 1 for part in parts)
            parts.append(spec.render_c(index) if hasattr(spec, "render_c") else _c_unit(index, spec))
            ranges.append((start, sum(part.count("\n") + 1 for part in parts), spec))
        parts.append(_c_main(specs))
        harness = work / "c_harness.c"
        harness.write_text("\n".join(parts), encoding="utf-8")
        binary = work / "c_harness"
        command = [
            # Same leniency as the C oracle build: legacy sources use
            # implicit int and implicit declarations.
            "clang", "-O0", "-g", "-w", "-Wno-error=implicit-int",
            "-Wno-error=implicit-function-declaration", "-fsanitize=address,undefined",
            "-fno-sanitize-recover=all", "-fno-omit-frame-pointer", *extra_flags,
            *[f"-I{item}" for item in [str(c_source.parent), *include_dirs]],
            str(harness), "-o", str(binary), "-lm",
            *([str(_write_stubs(work, stubs))] if stubs else []),
            *[str(item) for item in extra_sources],
        ]
        built = run_command(command, work, timeout=900)
        if built.status == "passed":
            return binary, specs
        missing = set(re.findall(r"undefined reference to [`']([A-Za-z_]\w*)'", built.stderr))
        if missing - stubs and not re.search(r"c_harness\.c:\d+:\d+: error", built.stderr):
            stubs |= missing
            continue
        bad = set()
        for match in re.finditer(r"c_harness\.c:(\d+):\d+: error", built.stderr):
            line = int(match.group(1))
            for start, end, spec in ranges:
                if start <= line <= end:
                    bad.add(spec.plan.unit_id)
        if not bad:
            for spec in specs:
                results[spec.plan.unit_id] = UnitBehavior(
                    spec.plan.unit_id, spec.function.name, "harness_build_failed",
                    "C oracle harness failed to build: " + built.stderr[-1500:], seed=seed,
                )
            return binary, []
        for spec in specs:
            if spec.plan.unit_id in bad:
                results[spec.plan.unit_id] = UnitBehavior(
                    spec.plan.unit_id, spec.function.name, "harness_build_failed",
                    "C oracle harness for this unit failed to build", seed=seed,
                )
        specs = [spec for spec in specs if spec.plan.unit_id not in bad]


# ---------------------------------------------------------------- Rust harness

RUST_PRELUDE = r"""
#![allow(unused_mut, unused_variables, unused_unsafe, non_snake_case, unused_parens, clippy::all)]
use std::fmt::Write as _;
fn sm_i(o: &mut String, v: i128) { let _ = write!(o, " {}", v); }
fn sm_f64(o: &mut String, v: f64) { if v.is_nan() { o.push_str(" nan"); } else { let _ = write!(o, " {:016x}", v.to_bits()); } }
fn sm_f32(o: &mut String, v: f32) { if v.is_nan() { o.push_str(" nan"); } else { let _ = write!(o, " {:08x}", v.to_bits()); } }
fn sm_s(o: &mut String, s: Option<&str>) {
    match s {
        None => o.push_str(" NULL"),
        Some(s) => {
            o.push_str(" \"");
            for b in s.bytes().take_while(|b| *b != 0) {
                if (32..127).contains(&b) && b != b'"' && b != b'\\' { o.push(b as char); } else { let _ = write!(o, "\\x{:02x}", b); }
            }
            o.push('"');
        }
    }
}
"""


def _rust_print(expr: str, rust: str) -> str:
    if rust == "bool":
        return f"sm_i(&mut o, ({expr}) as i128);"
    if rust == "f64":
        return f"sm_f64(&mut o, {expr});"
    if rust == "f32":
        return f"sm_f32(&mut o, {expr});"
    return f"sm_i(&mut o, ({expr}) as i128);"


def _rust_struct_print(expr: str, struct: StructInfo) -> list[str]:
    lines = []
    for item in _scalar_fields(struct):
        rust = struct_field_rust_type(item["type"])
        name = rust_identifier(item["name"])
        array = re.fullmatch(r"\[(\w+); (\d+)\]", rust)
        if array:
            lines.append(f"for sm_v in {expr}.{name}.iter() {{ {_rust_print('*sm_v', array.group(1))} }}")
        elif rust == STRING_FIELD:
            lines.append(f"sm_s(&mut o, {expr}.{name}.as_deref());")
        else:
            lines.append(_rust_print(f"{expr}.{name}", rust))
    return lines


def _rust_struct_literal(slot: _Slot, value: dict) -> str:
    fields = []
    for item in _scalar_fields(slot.struct):
        rust = struct_field_rust_type(item["type"])
        entry = value[item["name"]]
        if rust == STRING_FIELD:
            text = "None" if entry is None else f"Some(String::from({_rust_string(entry)}))"
        elif isinstance(entry, list):
            element = rust.split(";")[0].strip("[ ")
            text = "[" + ", ".join(_rust_literal(x, element) for x in entry) + "]"
        else:
            text = _rust_literal(entry, rust)
        fields.append(f"{rust_identifier(item['name'])}: {text}")
    return f"{slot.rust} {{ {', '.join(fields)} }}"


def _rust_unit(index: int, spec: _UnitSpec, crate: str) -> str:
    fn = f"{crate}::{rust_identifier(spec.function.name)}"
    lines = []
    for k, values in enumerate(spec.values):  # one function per case: rustc's memory grows with function size
        body, args, after = [], [], []
        for slot in spec.rust_params:
            value = values.get(slot.name)
            var = f"sm_p_{slot.name}"  # never collides with sm_r, sm_v, sm_e
            if value is None and slot.nullable:
                args.append("None")
                if slot.mutable or slot.kind == "struct":
                    after.append('o.push_str(" -");')
                continue
            wrap = (lambda text: f"Some({text})") if slot.nullable else (lambda text: text)
            if slot.kind == "callback":
                body.append(_rust_callback(slot))
                args.append(f"&mut {var}")
            elif slot.kind == "str" and slot.mutable:
                body.append(f"let mut {var}: String = String::from({_rust_string(value)});")
                args.append(f"&mut {var}")
                after.append(f"sm_s(&mut o, Some({var}.as_str()));")
            elif slot.kind == "str" and slot.by_ref:
                body.append(f"let {var}: String = String::from({_rust_string(value)});")
                body.append(f"let mut {var}_c: &str = {var}.as_str();")
                args.append(f"&mut {var}_c")
                after.append(f"sm_i(&mut o, {var}_c.as_ptr() as i128 - {var}.as_ptr() as i128);")
            elif slot.kind == "str":
                body.append(f"let {var}: String = String::from({_rust_string(value)});")
                args.append(wrap(f"{var}.as_str()"))
            elif slot.kind == "scalar":
                if slot.by_ref:
                    body.append(f"let mut {var}: {slot.rust} = {_rust_literal(value, slot.rust)};")
                    args.append(wrap(f"&mut {var}" if slot.mutable else f"&{var}"))
                    if slot.mutable:
                        after.append(_rust_print(var, slot.rust))
                else:
                    args.append(_rust_literal(value, slot.rust))
            elif slot.kind in {"slice", "array"}:
                items = ", ".join(_rust_literal(item, slot.rust) for item in value)
                kind = f"[{slot.rust}; {len(value)}]" if slot.kind == "array" else f"Vec<{slot.rust}>"
                literal = f"[{items}]" if slot.kind == "array" else f"vec![{items}]"
                body.append(f"let mut {var}: {kind} = {literal};")
                reference = f"&mut {var}" if slot.mutable else f"&{var}"
                args.append(reference if slot.kind == "array" else reference + "[..]")
                if slot.mutable:
                    after.append(f"for sm_v in {var}.iter() {{ {_rust_print('*sm_v', slot.rust)} }}")
            elif slot.kind == "grid":
                def literal(item):
                    if isinstance(item, list):
                        return "[" + ", ".join(literal(entry) for entry in item) + "]"
                    return _rust_literal(item, slot.rust)
                body.append(f"let mut {var} = {literal(value)};")
                args.append(f"&mut {var}" if slot.mutable else f"&{var}")
                if slot.mutable:
                    flatten = ".flatten()" * (len(slot.dims) - 1)
                    after.append(f"for sm_v in {var}.iter(){flatten} {{ {_rust_print('*sm_v', slot.rust)} }}")
            elif slot.kind == "struct":
                body.append(f"let mut {var} = {crate}::{_rust_struct_literal(slot, value)};")
                if slot.by_ref:
                    args.append(wrap(f"&mut {var}" if slot.mutable else f"&{var}"))
                else:
                    args.append(var)
                if slot.mutable:
                    after.extend(_rust_struct_print(var, slot.struct))
        call = f"{fn}({', '.join(args)})"
        if any(slot.kind == "callback" for slot in spec.rust_params) and spec.returns != "()":
            # The closure borrows `o`: end that borrow before printing the result.
            body.append(f"let sm_res = {call};")
            call = "sm_res"
        body.extend(_rust_return(spec, call))
        body.extend(after)
        lines.append(f"fn sm_c{k}() -> String {{ let mut o = String::new(); " + " ".join(body) + " o }")
    lines += [f"pub fn sm_unit_{index}(k: usize) -> String {{", "    match k {"]
    lines += [f"        {k} => sm_c{k}()," for k in range(len(spec.values))]
    lines += ["        _ => String::new(),", "    }", "}"]
    return "\n".join(lines)


def _rust_return(spec: _UnitSpec, call: str) -> list[str]:
    returns = spec.returns
    out_types = [slot.rust for slot in spec.outs]
    if returns == "()":
        return [f"{call};"]
    if returns.startswith("Result<"):
        if spec.outs:
            names = [f"sm_o{i}" for i in range(len(out_types))]
            pattern = names[0] if len(names) == 1 else "(" + ", ".join(names) + ")"
            prints = " ".join(_rust_print(name, kind) for name, kind in zip(names, out_types))
            return [f"match {call} {{ Ok({pattern}) => {{ o.push_str(\" ok\"); {prints} }} "
                    "Err(sm_e) => { o.push_str(\" err\"); sm_i(&mut o, sm_e as i128); } }"]
        inner = re.fullmatch(r"Result<(.+), i32>", returns).group(1)
        return [f"match {call} {{ Ok(sm_v) => {{ {_rust_print('sm_v', inner)} }} "
                "Err(sm_e) => { sm_i(&mut o, sm_e as i128); } }"]
    if returns.startswith("("):
        kinds = _split_tuple(returns)
        names = [f"sm_t{i}" for i in range(len(kinds))]
        destructure = names[0] if len(names) == 1 else "(" + ", ".join(names) + ")"
        return [f"let {destructure} = {call};",
                *[_rust_print(name, kind) for name, kind in zip(names, kinds)]]
    if returns == "Option<String>":
        return [f"let sm_r = {call};", "sm_s(&mut o, sm_r.as_deref());"]
    box = re.fullmatch(r"Box<(\w+)>", returns)
    if box:
        inner = box.group(1)
        if inner in SCALARS:
            return [f"let sm_r = {call};", _rust_print("*sm_r", inner)]
        return [f"let sm_r = {call};", *_rust_struct_print("sm_r", _struct_of(spec, inner))]
    if returns in SCALARS:
        return [f"let sm_r = {call};", _rust_print("sm_r", returns)]
    return [f"let sm_r = {call};", *_rust_struct_print("sm_r", _struct_of(spec, returns))]


def _build_rust(rust_root, work, specs, results, seed):
    crate = _crate_name(rust_root)
    harness = work / "rust_harness"
    while True:
        source = harness / "src"
        source.mkdir(parents=True, exist_ok=True)
        for old in source.glob("u*.rs"):
            old.unlink()
        modules = []
        for index, spec in enumerate(specs):
            (source / f"u{index}.rs").write_text(
                "#![allow(unused_mut, unused_variables, unused_parens)]\nuse super::*;\n"
                + (spec.render_rust(index, crate) if hasattr(spec, "render_rust") else _rust_unit(index, spec, crate))
                + "\n",
                encoding="utf-8",
            )
            modules.append(f"mod u{index};")
        dispatch = "\n".join(
            f"        {i} => u{i}::sm_unit_{i}," for i in range(len(specs))
        )
        counts = ", ".join(str(len(spec.values)) for spec in specs)
        (source / "main.rs").write_text(
            RUST_PRELUDE + "\n" + "\n".join(modules) + "\n"
            "fn main() {\n"
            "    std::panic::set_hook(Box::new(|_| {}));\n"
            "    let args: Vec<String> = std::env::args().collect();\n"
            "    let u: usize = args[1].parse().unwrap();\n"
            f"    let counts: [usize; {len(specs)}] = [{counts}];\n"
            "    let run: fn(usize) -> String = match u {\n"
            f"{dispatch}\n        _ => std::process::exit(3),\n    }};\n"
            "    let start: usize = args.get(2).map_or(0, |s| s.parse().unwrap());\n"
            "    for k in start..counts[u] {\n"
            "        let line = std::panic::catch_unwind(|| run(k)).unwrap_or_else(|_| \" PANIC\".to_string());\n"
            "        println!(\"{} |{}\", line, k);\n"
            "    }\n"
            "}\n",
            encoding="utf-8",
        )
        (harness / "Cargo.toml").write_text(
            "[package]\nname = \"safemap_unit_harness\"\nversion = \"0.1.0\"\nedition = \"2021\"\n\n"
            f"[dependencies]\n{crate} = {{ path = \"{rust_root.resolve().as_posix()}\" }}\n",
            encoding="utf-8",
        )
        if not specs:
            return None, specs
        built = run_command(
            # Debug profile: Rust overflow checks stay on, so a translation that
            # relies on silent wraparound where C does not wrap is caught.
            ["cargo", "build", "--quiet", "--message-format=short"],
            harness, timeout=1800,
        )
        binary = harness / "target" / "debug" / "safemap_unit_harness"
        if built.status == "passed":
            return binary, specs
        bad = {int(match.group(1)) for match in re.finditer(r"src/u(\d+)\.rs:\d+:\d+: error", built.stderr)}
        if not bad:
            for spec in specs:
                results[spec.plan.unit_id] = UnitBehavior(
                    spec.plan.unit_id, spec.function.name, "harness_build_failed",
                    "Rust harness failed to build: " + built.stderr[-1500:], seed=seed,
                )
            return None, []
        for index in sorted(bad):
            spec = specs[index]
            results[spec.plan.unit_id] = UnitBehavior(
                spec.plan.unit_id, spec.function.name, "harness_build_failed",
                "Rust harness for this unit failed to build (interface mismatch)", seed=seed,
            )
        specs = [spec for i, spec in enumerate(specs) if i not in bad]


def _crate_name(rust_root: Path) -> str:
    text = (rust_root / "Cargo.toml").read_text(encoding="utf-8")
    match = re.search(r'^name\s*=\s*"([^"]+)"', text, re.MULTILINE)
    return match.group(1).replace("-", "_") if match else "crate"


# ---------------------------------------------------------------- compare

def _parse_lines(text: str) -> dict[int, str]:
    lines = {}
    for line in text.splitlines():
        body, sep, index = line.rpartition(" |")
        if sep and index.isdigit():
            lines[int(index)] = body.strip()
    return lines


def _run_c_oracle(c_binary, index, total, work, *, stop_early=True):
    """Run cases of one unit on the C oracle, restarting after each abort.

    Returns (lines by case, undefined case indices, {"timeout": case or None,
    "stopped": bool}). With `stop_early`, a timeout ends the run and the run
    stops once the unit cannot reach MIN_DEFINED_FRACTION; without it (call
    sequences), a timed-out case counts as undefined and the run continues.
    """
    env = dict(os.environ)
    env["ASAN_OPTIONS"] = "detect_leaks=0:abort_on_error=0:halt_on_error=1:symbolize=0"
    env["UBSAN_OPTIONS"] = "halt_on_error=1:print_stacktrace=0"
    c_lines: dict[int, str] = {}
    undefined: list[int] = []
    state = {"timeout": None, "stopped": False}
    start = 0
    while start < total:
        run = run_command([str(c_binary), str(index), str(start)], work, timeout=120, env=env)
        got = _parse_lines(run.stdout)
        c_lines.update(got)
        if run.status == "passed":
            return c_lines, undefined, state
        last = max([k for k in got if k >= start], default=start - 1)
        if run.reason and "Timed out" in run.reason:
            if stop_early:
                state["timeout"] = last + 1
                return c_lines, undefined, state
            undefined.append(last + 1)
        elif "Sanitizer" in run.stderr or "runtime error:" in run.stderr:
            undefined.append(last + 1)
            # Past this point the unit cannot reach MIN_DEFINED_FRACTION: stop
            # restarting the oracle case by case (same verdict, much sooner).
            if stop_early and len(undefined) > total - MIN_DEFINED_FRACTION * total:
                state["stopped"] = last + 2 < total
                return c_lines, undefined, state
        else:
            # Defined termination (abort, exit, failed assert): Rust must panic.
            c_lines[last + 1] = "PANIC"
        start = last + 2
    return c_lines, undefined, state


def _run_rust(rust_binary, index, total, work, *, timeout) -> dict[int, str]:
    """Output of each case, restarting after a deliberate abort or exit: the
    same termination as the C oracle's PANIC. A crash (stack overflow, failed
    allocation, other signals) or a timeout ends the run."""
    lines: dict[int, str] = {}
    start = 0
    while start < total:
        run = run_command([str(rust_binary), str(index), str(start)], work, timeout=timeout)
        got = _parse_lines(run.stdout)
        lines.update(got)
        crashed = "has overflowed its stack" in run.stderr or "memory allocation of" in run.stderr
        code = run.exit_code
        if run.status == "passed" or code is None or crashed or not (code > 0 or code == -signal.SIGABRT):
            break
        last = max([k for k in got if k >= start], default=start - 1)
        lines[last + 1] = "PANIC"
        start = last + 2
    return lines


def _compare(index, spec, c_binary, rust_binary, work, seed) -> UnitBehavior:
    total = len(spec.values)
    result = UnitBehavior(spec.plan.unit_id, spec.function.name, "failed", cases=total, seed=seed)
    if spec.llm_cases:
        result.llm_cases = spec.llm_cases
        result.generator = GENERATOR + "+llm-inputs"
    c_lines, undefined, oracle = _run_c_oracle(c_binary, index, total, work)
    if oracle["timeout"] is not None:
        result.status, result.reason = "c_oracle_timeout", f"C oracle did not terminate at case {oracle['timeout']}"
        return result
    result.undefined_cases = len(undefined)
    defined = [k for k in range(total) if k in c_lines]
    result.defined_cases = len(defined)
    if spec.coverage:
        # Coverage of the inputs that count: defined cases only.
        per_case, random_cases = spec.coverage["per_case"], spec.coverage["random_cases"]
        result.edges = spec.coverage["edges"]
        result.guided_cases = spec.coverage["guided_cases"]
        result.random_edges_covered = len(set().union(*(per_case[k] for k in defined if k < random_cases)))
        result.edges_covered = len(set().union(*(per_case[k] for k in defined if k < len(per_case))))
    if result.defined_cases < MIN_DEFINED_FRACTION * total:
        result.status = "insufficient_defined_inputs"
        stopped = oracle["stopped"]
        result.reason = (
            f"C oracle had undefined behavior on {'at least ' if stopped else ''}"
            f"{len(undefined)}/{total} inputs"
        )
        return result
    rust_lines = _run_rust(rust_binary, index, total, work, timeout=120)
    for k in defined:
        if rust_lines.get(k) == c_lines[k]:
            result.matched += 1
        else:
            result.mismatched += 1
            if result.first_mismatch is None:
                result.first_mismatch = {
                    "case": k,
                    "inputs": {key: _jsonable(value) for key, value in spec.values[k].items()},
                    "c": c_lines[k],
                    "rust": rust_lines.get(k, "<no output>"),
                }
    if result.mismatched == 0 and result.matched == result.defined_cases:
        result.status = "passed"
        result.reason = (
            f"{result.matched} defined inputs matched; "
            f"{result.undefined_cases} undefined-behavior inputs excluded"
        )
        if result.edges:
            result.weakly_validated = result.edges_covered < WEAK_COVERAGE * result.edges
            result.reason += f"; edge coverage {result.edges_covered}/{result.edges}"
    else:
        result.reason = f"{result.mismatched}/{result.defined_cases} defined inputs differed"
    return result


def _jsonable(value):
    if isinstance(value, float) and value != value:
        return "nan"
    return value
