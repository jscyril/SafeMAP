from __future__ import annotations

import re

from ..models import DetectedIdiom, FunctionInfo

PATTERN_RUST = {
    "pointer_length_array": "Use &[T] or &mut [T]",
    "fixed_size_array": "Use &[T; N] or &mut [T; N]",
    "output_parameter": "Return the value, preferably in Result",
    "nullable_pointer": "Use Option<&T> or Option<&mut T>",
    "manual_allocation": "Use Box<T> or Vec<T>",
    "error_code_return": "Use Result<T, ErrorCode>",
    "lock_unlock": "Use Mutex/RwLock guard RAII",
    "c_string": "Use CStr/CString at FFI boundaries or str/String internally",
    "struct_pointer": "Use a reference or owned struct",
    "boolean_int": "Use bool",
    "array_reference": "Use &[[T; M]; N] or &mut [[T; M]; N]",
    "c_string_cursor": "Use &str and byte indices instead of pointer arithmetic",
    "input_borrow": "Use &T (shared borrow)",
    "mutable_borrow": "Use &mut T (exclusive borrow)",
    "callback": (
        "Use a closure parameter &mut dyn FnMut(..); call it without its void * "
        "context arguments, which the closure captures"
    ),
    "callback_context": "Drop this parameter: the callback closure captures the context",
    "mutable_c_string": (
        "Use &mut String: edit it in place (push_str, insert, remove, truncate) "
        "where C writes into the NUL-terminated buffer"
    ),
    "nullable_c_string": "Use Option<&str>; None where C passes NULL",
    "string_cursor_ref": (
        "Use &mut &str: read through it and advance it with `*s = &s[n..]` "
        "where C reads `**s` and moves `*s`"
    ),
}


TRUTH_CONSTANTS = {"0", "1", "true", "false"}


def _is_truth_value(expression: str) -> bool:
    """Whether a C expression can only be zero or "true": a comparison, a
    logical operator, a ctype predicate, 0 or 1, or a choice between those."""
    text = re.sub(r"'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"", "0", expression).strip()
    # Only operators outside brackets decide the type of the whole expression.
    depth, top = 0, ""
    for char in text:
        depth -= char in ")]"
        top += char if depth == 0 else " "
        depth += char in "(["
    if text.startswith("(") and top.strip("() ") == "" and top.count("(") == 1:
        return _is_truth_value(text[1:-1])
    # ctype predicates return an unspecified nonzero value for true
    # (glibc's isalpha gives 1024), so only zero/nonzero is defined.
    if text in TRUTH_CONSTANTS or CTYPE_PREDICATE.fullmatch(text):
        return True
    if "?" in top:
        start, nested = top.index("?"), 0
        for index in range(start + 1, len(top)):
            nested += {"?": 1, ":": -1}.get(top[index], 0)
            if nested < 0:
                return _is_truth_value(text[start + 1:index]) and _is_truth_value(text[index + 1:])
        return False
    if "&&" in top or "||" in top:
        return True
    operators = top.replace("->", " ")
    if re.search(r"==|!=|<=|>=|(?<!<)<(?!<)|(?<!>)>(?!>)", operators):
        return not re.search(r"[&|^]", operators)  # these bind looser than a comparison
    return operators.startswith("!") and not re.search(r"[-+*/%&|^<>]", operators)


def detect_idioms(function: FunctionInfo) -> list[DetectedIdiom]:
    idioms: list[DetectedIdiom] = []
    for fact in function.pointer_facts:
        idiom_type = fact.usage_kind
        parameter = next(
            (
                item
                for item in function.parameters
                if item.name == fact.variable
            ),
            None,
        )
        if (
            parameter is not None
            and parameter.is_pointer
            and re.search(r"\bstruct\s+[A-Za-z_]\w*", parameter.c_type)
            and fact.usage_kind in {
                "input_borrow",
                "output_parameter",
                "mutable_borrow",
            }
        ):
            idiom_type = "struct_pointer"
        if idiom_type in {"owned_allocation", "manual_free"}:
            idiom_type = "manual_allocation"
        if idiom_type not in PATTERN_RUST:
            continue
        idioms.append(_idiom(
            function, idiom_type, [fact.variable],
            PATTERN_RUST[idiom_type], fact.confidence, fact.evidence,
        ))
    output_params = [
        item.variable for item in function.pointer_facts
        if item.usage_kind == "output_parameter"
    ]
    if output_params and function.return_type.strip() in {
        "int", "long", "short", "signed int", "unsigned int",
    }:
        idioms.append(_idiom(
            function, "error_code_return", output_params,
            PATTERN_RUST["error_code_return"], 0.86,
            "Integer status return is combined with written output parameter",
        ))
    if (
        any(item.usage_kind == "nullable_pointer" for item in function.pointer_facts)
        and re.search(r"\breturn\s+-\s*\d+\s*;", function.body)
    ):
        idioms.append(_idiom(
            function, "error_code_return", [],
            PATTERN_RUST["error_code_return"], 0.82,
            "A negative sentinel is returned when a nullable pointer is absent",
        ))
    body = function.body
    if (
        re.search(r"\b(?:malloc|calloc|realloc|free)\s*\(", body)
        and not any(item.idiom_type == "manual_allocation" for item in idioms)
    ):
        idioms.append(_idiom(
            function, "manual_allocation", [],
            PATTERN_RUST["manual_allocation"], 0.98,
            "Manual allocation API is called",
        ))
    if (
        re.search(r"\b(?:pthread_mutex_lock|mutex_lock)\s*\(", body)
        and re.search(r"\b(?:pthread_mutex_unlock|mutex_unlock)\s*\(", body)
    ):
        idioms.append(_idiom(
            function, "lock_unlock", [],
            PATTERN_RUST["lock_unlock"], 0.95,
            "Matched lock and unlock calls",
        ))
    string_calls = re.findall(
        r"\b(?:strlen|strcmp|strcpy|strncpy)\s*\(\s*([A-Za-z_]\w*)",
        body,
    )
    if string_calls:
        idioms.append(_idiom(
            function, "c_string", sorted(set(string_calls)),
            PATTERN_RUST["c_string"], 0.8,
            "C string API is called",
        ))
    returned_expressions = re.findall(r"\breturn\s+([^;]+);", body)
    # Every return must be a truth value: a function that also returns -1 (or a
    # three-way order) would lose that value as a bool, and the tests with it.
    has_boolean_return = all(map(_is_truth_value, returned_expressions)) and any(
        expression.strip() not in TRUTH_CONSTANTS for expression in returned_expressions
    )
    if (
        function.return_type.strip() in {"int", "unsigned int", "long", "short"}
        and has_boolean_return
    ):
        idioms.append(_idiom(
            function, "boolean_int", [],
            PATTERN_RUST["boolean_int"], 0.86,
            "Integer return value is produced from a boolean comparison",
        ))
    unique: dict[tuple[str, tuple[str, ...]], DetectedIdiom] = {}
    for item in idioms:
        unique[(item.idiom_type, tuple(item.variables))] = item
    # A plain borrow is only worth naming when no richer idiom covers the variable.
    covered = {
        variable for item in unique.values()
        if item.idiom_type not in BORROW_IDIOMS for variable in item.variables
    }
    return [
        item for item in unique.values()
        if item.idiom_type not in BORROW_IDIOMS or not set(item.variables) <= covered
    ]


BORROW_IDIOMS = {"input_borrow", "mutable_borrow"}

CTYPE_PREDICATE = re.compile(
    r"!?\s*\(?\s*(?:isalpha|isdigit|isalnum|isspace|isupper|islower|isxdigit|"
    r"ispunct|iscntrl|isprint|isgraph|isblank)\s*\([^()]*\)\s*\)?"
)


def _idiom(
    function: FunctionInfo,
    idiom_type: str,
    variables: list[str],
    suggested: str,
    confidence: float,
    evidence: str,
) -> DetectedIdiom:
    return DetectedIdiom(
        idiom_type=idiom_type,
        location=f"{function.file}:{function.start_line}",
        variables=variables,
        suggested_rust_pattern=suggested,
        confidence=confidence,
        evidence=evidence,
    )
