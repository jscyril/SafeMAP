from __future__ import annotations

import re

from ..models import CAnalysis, EligibilityResult, FunctionInfo
from .c_analyzer import writes_global

SAFE_CATEGORIES = {
    "safe_translatable",
    "safe_translatable_with_api_change",
}

ELIGIBILITY_CATEGORIES = (
    "safe_translatable",
    "safe_translatable_with_api_change",
    "requires_safe_wrapper",
    "requires_manual_refactor",
    "unsafe_required",
    "unsupported",
)

CANDIDATE_DECISIONS = (
    "candidate_safe",
    "manual_refactor_required",
    "unsafe_required",
    "unknown",
)

UNSUPPORTED_PATTERNS = (
    ("union_usage", re.compile(r"\bunion\b")),
    ("function_pointer", re.compile(r"\(\s*\*\s*[A-Za-z_]\w*\s*\)\s*\(")),
    ("inline_assembly", re.compile(r"\b(?:asm|__asm__)\b")),
    ("volatile_access", re.compile(r"\bvolatile\b")),
    ("setjmp_longjmp", re.compile(r"\b(?:setjmp|longjmp)\s*\(")),
)

INTEGER_CAST = re.compile(
    r"\(\s*(?:uintptr_t|intptr_t|size_t|long|int)\s*\)\s*([A-Za-z_]\w*)"
)

# memcpy/memmove/memset are not listed: on planned slices they become
# copy_from_slice, copy_within, and fill, and validation checks the result.
UNSAFE_REQUIRED_CALLS = {
    "fopen", "fclose", "fread", "fwrite",
}

SUPPORTED_POINTER_KINDS = {
    "array_reference",
    "c_string_cursor",
    "pointer_length_array",
    "fixed_size_array",
    "output_parameter",
    "nullable_pointer",
    "owned_allocation",
    "manual_free",
    "input_borrow",
    "mutable_borrow",
    "callback",
    "callback_context",
    "mutable_c_string",
    "nullable_c_string",
    "string_cursor_ref",
}

API_CHANGE_IDIOMS = {
    "string_cursor_ref",
    "mutable_c_string",
    "nullable_c_string",
    "callback",
    "callback_context",
    "array_reference",
    "c_string_cursor",
    "input_borrow",
    "mutable_borrow",
    "pointer_length_array",
    "fixed_size_array",
    "output_parameter",
    "nullable_pointer",
    "manual_allocation",
    "error_code_return",
    "c_string",
    "boolean_int",
    "struct_pointer",
}


def classify_analysis(analysis: CAnalysis) -> list[EligibilityResult]:
    mutable_globals = {
        item.name for item in analysis.globals
        if item.mutable and item.written and item.allocator_hook is None
    }
    # An allocator hook is only reconfigured by a setter; units that just call
    # it allocate, which safe Rust does natively. The setter itself is state.
    hooks = [
        item for item in analysis.globals
        if item.mutable and item.written and item.allocator_hook is not None
    ]
    return [
        classify_function(
            function, f"unit_{index}",
            mutable_globals | {
                item.name for item in hooks if writes_global(function, item)
            },
        )
        for index, function in enumerate(analysis.functions)
    ]


def classify_function(
    function: FunctionInfo,
    unit_id: str,
    mutable_globals: set[str] | None = None,
) -> EligibilityResult:
    unsupported = _unsupported_features(function)
    touched_globals = _touched_globals(function, mutable_globals or set())
    pointer_roles = _pointer_roles(function)
    reasons: list[str] = []

    if unsupported:
        category = "unsupported"
        reasons.append("Unsupported C construct detected")
    elif _requires_unsafe(function):
        category = "unsafe_required"
        reasons.append("Function depends on operations that normally require unsafe Rust or FFI")
    elif touched_globals:
        category = "requires_manual_refactor"
        reasons.append(
            "Function reads or writes mutable global state: "
            + ", ".join(touched_globals)
        )
    elif _has_unknown_pointer(function):
        category = "requires_manual_refactor"
        reasons.append("Pointer role, ownership, or aliasing could not be resolved statically")
    elif _has_complex_aliasing(function):
        category = "requires_manual_refactor"
        reasons.append("Multiple mutable pointer-like parameters create unresolved aliasing risk")
    elif any(item.idiom_type in API_CHANGE_IDIOMS for item in function.idioms):
        category = "safe_translatable_with_api_change"
        reasons.append("Safe translation is possible with a Rust-native API change")
    else:
        category = "safe_translatable"
        reasons.append("No unsupported constructs or unresolved pointer hazards detected")

    return EligibilityResult(
        unit_id=unit_id,
        function=function.name,
        category=category,
        reasons=reasons,
        unsupported_features=unsupported,
        pointer_roles=pointer_roles,
        eligible_for_safe_translation=category in SAFE_CATEGORIES,
        candidate_decision=_candidate_decision(category),
    )


def _touched_globals(function: FunctionInfo, names: set[str]) -> list[str]:
    body = _strip_comments_and_strings(function.body)
    return sorted(
        name for name in names
        if re.search(rf"(?<![\w.>]){re.escape(name)}\b", body)
    )


def _strip_comments_and_strings(source: str) -> str:
    source = re.sub(r"/\*.*?\*/", " ", source, flags=re.DOTALL)
    source = re.sub(r"//[^\n]*", " ", source)
    return re.sub(r'"(?:\\.|[^"\\])*"', '""', source)


def _candidate_decision(category: str) -> str:
    if category in SAFE_CATEGORIES:
        return "candidate_safe"
    if category == "unsafe_required":
        return "unsafe_required"
    if category in {"requires_safe_wrapper", "requires_manual_refactor"}:
        return "manual_refactor_required"
    return "unknown"


def _unsupported_features(function: FunctionInfo) -> list[str]:
    callbacks = {item.variable for item in function.pointer_facts if item.usage_kind == "callback"}
    features = [
        name for name, pattern in UNSUPPORTED_PATTERNS
        if pattern.search(function.body)
        # `(*out)(...)` on a resolved callback parameter becomes a closure call.
        and not (name == "function_pointer" and callbacks and all(
            match.group(1) in callbacks
            for match in re.finditer(r"\(\s*\*\s*([A-Za-z_]\w*)\s*\)\s*\(", function.body)
        ))
    ]
    if any(item.usage_kind == "function_pointer" for item in function.pointer_facts):
        features.append("function_pointer")
    if _casts_pointer_to_integer(function):
        features.append("pointer_integer_cast")
    return sorted(set(features))


def _casts_pointer_to_integer(function: FunctionInfo) -> bool:
    """`(size_t)len` is an ordinary integer cast; only a cast of a pointer is."""
    pointers = {item.name for item in function.parameters if item.is_pointer}
    body = _strip_comments_and_strings(function.body)
    for match in INTEGER_CAST.finditer(body):
        name = match.group(1)
        if name == "sizeof":
            continue
        # A local declared as `T *name` (or `T **name`) is a pointer too.
        declared_pointer = re.search(
            rf"\b[A-Za-z_]\w*\s*\*+\s*{re.escape(name)}\s*[=;,\[)]", body,
        )
        if name in pointers or declared_pointer:
            return True
    return False


def _requires_unsafe(function: FunctionInfo) -> bool:
    if re.search(r"\bextern\b", function.body):
        return True
    return any(call in UNSAFE_REQUIRED_CALLS for call in function.calls)


def _has_unknown_pointer(function: FunctionInfo) -> bool:
    return any(
        item.usage_kind not in SUPPORTED_POINTER_KINDS
        or item.usage_kind in {"unknown_raw_pointer", "pointer_arithmetic"}
        for item in function.pointer_facts
    )


def _has_complex_aliasing(function: FunctionInfo) -> bool:
    mutable_pointers = [
        parameter.name for parameter in function.parameters
        if parameter.is_pointer and not parameter.is_const
    ]
    written = [
        name for name in mutable_pointers
        if _pointer_is_written(function.body, name)
    ]
    if len(written) <= 1:
        return False
    output_parameters = {
        fact.variable for fact in function.pointer_facts
        if fact.usage_kind == "output_parameter"
    }
    return not all(
        name in output_parameters and _has_only_direct_output_assignment(function, name)
        for name in written
    )


def _has_only_direct_output_assignment(function: FunctionInfo, name: str) -> bool:
    escaped = re.escape(name)
    return (
        re.search(rf"\*\s*{escaped}\s*=", function.body) is not None
        and re.search(rf"\*\s*{escaped}\s*(?:[+\-*/]=|\+\+|--)", function.body) is None
        and re.search(rf"\b{escaped}\s*\[", function.body) is None
    )


def _pointer_is_written(body: str, name: str) -> bool:
    escaped = re.escape(name)
    return bool(
        re.search(
            rf"\*\s*{escaped}\s*(?:[+\-*/]?=|\+\+|--)",
            body,
        )
        or re.search(
            rf"\b{escaped}\s*\[[^\]]+\]\s*(?:[+\-*/]?=|\+\+|--)",
            body,
        )
    )


def _pointer_roles(function: FunctionInfo) -> dict[str, list[str]]:
    roles: dict[str, list[str]] = {}
    for fact in function.pointer_facts:
        roles.setdefault(fact.variable, []).append(_normalize_role(fact.usage_kind))
    return {name: sorted(set(values)) for name, values in roles.items()}


def _normalize_role(kind: str) -> str:
    return {
        "pointer_length_array": "array_pointer",
        "output_parameter": "output_pointer",
        "input_borrow": "input_pointer",
        "mutable_borrow": "inout_pointer",
        "manual_free": "owned_allocation",
        "unknown_raw_pointer": "unknown_pointer",
        "c_string_cursor": "input_pointer",
    }.get(kind, kind)
