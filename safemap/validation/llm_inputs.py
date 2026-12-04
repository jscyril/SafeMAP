"""LLM-written inputs for weakly covered C functions.

Random and coverage-guided mutation miss branches guarded by values that are
not literals of the body (a computed threshold, a parsed number, a keyword
built at run time). For a function whose edge coverage stays below
WEAK_COVERAGE, a model reads the C function, never a translation, and
proposes inputs aimed at the branches not yet taken (as the discriminator in
ACToR, arXiv 2510.03879, does for whole programs). Inputs that reach a new
edge are kept.

They are generated once per corpus, before any translation
(`scripts/generate_llm_inputs.py`), and frozen in a file that
`validation.extra_inputs` names. Every lane is then tested on the same inputs,
acceptance alone uses them, and the repair loop never sees them. Entries are
keyed by a hash of the C source and by the target signature, so a changed
source or a different interface gets none.
"""
from __future__ import annotations

import hashlib
import json
import math
import random
import re
from pathlib import Path

from ..llm.client import ProviderUnavailable

ROUNDS = 2
PER_ROUND = 16
MAX_TEXT = 4096
DERIVED = {"length", "out", "callback", "context"}  # filled by the harness, not the model
_BAD = object()

SYSTEM_PROMPT = (
    "You write test inputs for a C function. Reply with a JSON array of input "
    "objects only, with no prose and no Markdown fences."
)

TEMPLATE = """Write test inputs for the C function below. The current inputs reach
<<<COVERED>>> of its <<<EDGES>>> branch edges. Write <<<COUNT>>> inputs that each take a
branch the examples are unlikely to reach: exact keywords or delimiters the
code compares against, boundary values of every comparison, empty and
maximal lengths, values that make loops run zero, one or many times, and
values that reach error returns.

C function:
<<<C_FUNCTION>>>

Parameters (use exactly these keys; any key you leave out gets a random value):
<<<SLOTS>>>

Example inputs already tested:
<<<EXAMPLES>>>

Reply with a JSON array of <<<COUNT>>> objects.
"""


def input_key(c_source: Path, function: str) -> str:
    digest = hashlib.sha256(Path(c_source).read_bytes()).hexdigest()[:16]
    return f"{digest}:{function}"


def load(path: str | Path | None) -> dict:
    if not path:
        return {}
    return json.loads(Path(path).read_text(encoding="utf-8"))


def inputs_for(spec, c_source: Path, extra: dict, seed: int) -> list[dict]:
    """The frozen inputs that apply to this unit, re-validated: the file is
    data from outside the harness."""
    entry = extra.get(input_key(c_source, spec.function.name))
    if not entry or entry.get("signature") != spec.plan.target_signature:
        return []
    rng = random.Random(f"{seed}:llm:{spec.function.name}")
    return [v for v in (coerce(spec, raw, rng) for raw in entry.get("inputs", [])) if v is not None]


def generate(specs, client, c_source: Path, work: Path, include_dirs: list[str], seed: int,
             *, threshold: float, rounds: int = ROUNDS, per_round: int = PER_ROUND) -> dict:
    """Entries for every weakly covered spec (after `guide` ran on them)."""
    from .coverage_guided import measure

    state = {}
    for spec in specs:
        edges = spec.coverage.get("edges", 0)
        covered = set().union(*spec.coverage.get("per_case", [set()]))
        if edges and len(covered) < threshold * edges:
            state[id(spec)] = {"spec": spec, "covered": covered, "before": len(covered),
                               "kept": [], "models": [], "errors": [],
                               "rng": random.Random(f"{seed}:llm:{spec.function.name}")}
    for round_index in range(rounds):
        batches = []
        for st in state.values():
            spec = st["spec"]
            if len(st["covered"]) >= spec.coverage["edges"]:
                continue
            try:
                response = client.generate(_prompt(spec, len(st["covered"]), per_round, st["kept"]),
                                           SYSTEM_PROMPT)
            except ProviderUnavailable:
                raise
            except Exception as error:  # recorded; the unit keeps its other inputs
                st["errors"].append(str(error)[:300])
                continue
            if response.model and response.model not in st["models"]:
                st["models"].append(response.model)
            candidates = [v for v in (coerce(spec, raw, st["rng"]) for raw in parse(response.text))
                          if v is not None]
            batches.append((spec, candidates))
        if not batches:
            break
        measured = measure(batches, c_source, work / f"llm_round_{round_index}", include_dirs, seed)
        for spec, candidates in batches:
            st = state[id(spec)]
            for values, edges in zip(candidates, measured[id(spec)]):
                if edges and edges - st["covered"]:
                    st["covered"] |= edges
                    st["kept"].append(values)
    return {
        input_key(c_source, st["spec"].function.name): {
            "function": st["spec"].function.name,
            "signature": st["spec"].plan.target_signature,
            "models": st["models"],
            "edges": st["spec"].coverage["edges"],
            "edges_before": st["before"],
            "edges_after": len(st["covered"]),
            "errors": st["errors"],
            "inputs": st["kept"],
        }
        for st in state.values()
    }


def _prompt(spec, covered: int, count: int, kept: list[dict]) -> str:
    examples = [_visible(spec, v) for v in (spec.values[:3] + kept[-3:])]
    replacements = {
        "<<<COVERED>>>": str(covered),
        "<<<EDGES>>>": str(spec.coverage["edges"]),
        "<<<COUNT>>>": str(count),
        "<<<C_FUNCTION>>>": spec.function.body,
        "<<<SLOTS>>>": "\n".join(f"- {s.name}: {_describe(s)}" for s in spec.c_args if s.kind not in DERIVED),
        "<<<EXAMPLES>>>": "\n".join(json.dumps(e) for e in examples),
    }
    prompt = TEMPLATE
    for marker, value in replacements.items():
        prompt = prompt.replace(marker, value)
    return prompt


def _visible(spec, values: dict) -> dict:
    return {s.name: values.get(s.name) for s in spec.c_args if s.kind not in DERIVED}


def _describe(slot) -> str:
    from .unit_harness import _integer_range

    def scalar(rust):
        if rust == "bool":
            return "true or false"
        if rust in {"f32", "f64"}:
            return "a number"
        low, high = _integer_range(rust)
        return f"an integer in [{low}, {high}]" + (" (a character code)" if rust in {"u8", "i8"} else "")

    null = " or null" if slot.nullable else ""
    if slot.kind == "scalar":
        return scalar(slot.rust) + null
    if slot.kind == "str":
        return f"a string (NUL-terminated in C, so no \\u0000){null}"
    if slot.kind == "slice":
        extra = "; a string is taken as its UTF-8 bytes" if slot.rust in {"u8", "i8"} else ""
        return f"a list of {scalar(slot.rust)}{', at least one' if slot.mutable else ''}{extra}{null}"
    if slot.kind == "array":
        return f"a list of exactly {slot.length} of {scalar(slot.rust)}{null}"
    if slot.kind == "grid":
        return f"nested lists of shape {slot.dims}, each item {scalar(slot.rust)}"
    if slot.kind == "struct":
        return f"an object with fields {[f['name'] for f in _fields(slot)]}{null}"
    return "a value"


def _fields(slot):
    from .unit_harness import _scalar_fields
    return _scalar_fields(slot.struct)


def parse(text: str) -> list:
    """The first JSON array in a reply; anything else yields no inputs."""
    text = re.sub(r"^```\w*\s*|\s*```\s*$", "", text.strip())
    start = text.find("[")
    if start < 0:
        return []
    try:
        value, _ = json.JSONDecoder().raw_decode(text[start:])
    except ValueError:
        return []
    return value if isinstance(value, list) else []


# ---------------------------------------------------------------- validation

def coerce(spec, raw, rng: random.Random) -> dict | None:
    """A harness input from a model-written object, or None if any value is
    not of the slot's type and range (out-of-range values are refused, not
    clamped: a clamped input is not the one the model meant)."""
    from .unit_harness import _case_values, _sync_lengths

    if not isinstance(raw, dict):
        return None
    values = _case_values(spec, rng)
    for slot in spec.c_args:
        if slot.kind in DERIVED or slot.name not in raw:
            continue
        value = _slot_value(slot, raw[slot.name], values.get(slot.name))
        if value is _BAD:
            return None
        values[slot.name] = value
    _sync_lengths(spec, values)
    return values


def _slot_value(slot, value, default):
    if value is None:
        return None if slot.nullable else _BAD
    if slot.kind == "scalar":
        return _scalar(value, slot.rust)
    if slot.kind == "str":
        return _text(value)
    if slot.kind in {"slice", "array"}:
        if isinstance(value, str) and slot.rust in {"u8", "i8"}:
            value = [b - 256 if slot.rust == "i8" and b > 127 else b for b in value.encode("utf-8")]
        items = _items(value, slot.rust)
        if items is _BAD or len(items) > MAX_TEXT:
            return _BAD
        if slot.kind == "array" and len(items) != slot.length:
            return _BAD
        if slot.kind == "slice" and slot.mutable and not items:
            return _BAD
        return items
    if slot.kind == "grid":
        return _grid(value, slot.dims, slot.rust)
    if slot.kind == "struct":
        return _struct(slot, value, default)
    return _BAD


def _scalar(value, rust: str):
    from .unit_harness import _integer_range

    if rust == "bool":
        return value if isinstance(value, bool) else (bool(value) if value in (0, 1) else _BAD)
    if isinstance(value, bool):
        return _BAD
    if rust in {"f32", "f64"}:
        return float(value) if isinstance(value, (int, float)) and math.isfinite(value) else _BAD
    if isinstance(value, str) and len(value) == 1 and rust in {"u8", "i8"} and ord(value) < 128:
        value = ord(value)
    if not isinstance(value, int):
        return _BAD
    low, high = _integer_range(rust)
    return value if low <= value <= high else _BAD


def _text(value):
    if not isinstance(value, str) or len(value) > MAX_TEXT:
        return _BAD
    if any(c == "\0" or 0xD800 <= ord(c) <= 0xDFFF for c in value):
        return _BAD
    return value


def _items(value, rust):
    if not isinstance(value, list):
        return _BAD
    items = [_scalar(v, rust) for v in value]
    return _BAD if any(v is _BAD for v in items) else items


def _grid(value, dims, rust):
    if not dims:
        return _scalar(value, rust)
    if not isinstance(value, list) or len(value) != dims[0]:
        return _BAD
    rows = [_grid(v, dims[1:], rust) for v in value]
    return _BAD if any(r is _BAD for r in rows) else rows


def _struct(slot, value, default):
    from .unit_harness import STRING_FIELD, struct_field_rust_type

    if not isinstance(value, dict):
        return _BAD
    result = dict(default) if isinstance(default, dict) else {}
    for item in _fields(slot):
        name = item["name"]
        if name not in value:
            if name not in result:
                return _BAD  # a null default struct has no field values to fall back on
            continue
        rust = struct_field_rust_type(item["type"])
        field = value[name]
        if rust == STRING_FIELD:
            parsed = None if field is None else _text(field)
        else:
            array = re.fullmatch(r"\[(\w+); (\d+)\]", rust or "")
            if array:
                parsed = _items(field, array.group(1))
                if parsed is not _BAD and len(parsed) != int(array.group(2)):
                    parsed = _BAD
            else:
                parsed = _scalar(field, rust)
        if parsed is _BAD:
            return _BAD
        result[name] = parsed
    return result
