from __future__ import annotations

import re
from typing import TYPE_CHECKING

from ..analysis.pointer_classifier import callback_signature, is_context_type, pointer_to_array_dims
from ..models import FunctionInfo

if TYPE_CHECKING:
    from ..analysis.handle_types import HandleAnalysis

C_TO_RUST = {
    "int": "i32",
    "unsigned int": "u32",
    "long": "i64",
    "unsigned long": "u64",
    "long long": "i64",
    "long long int": "i64",
    "unsigned long long": "u64",
    "unsigned long long int": "u64",
    "short": "i16",
    "unsigned short": "u16",
    "char": "i8",
    "unsigned char": "u8",
    "float": "f32",
    "double": "f64",
    "size_t": "usize",
    "void": "()",
    "_Bool": "bool",
    "bool": "bool",
    "signed char": "i8",
    "short int": "i16",
    "unsigned short int": "u16",
    "long int": "i64",
    "unsigned long int": "u64",
    "long unsigned int": "u64",
    "unsigned": "u32",
}

SCALAR_RUST_TYPES = {
    "i8", "u8", "i16", "u16", "i32", "u32", "i64", "u64", "usize",
    "f32", "f64", "bool",
}

# Pointee types that have no safe, behaviorally testable Rust counterpart in
# the planner's type vocabulary. A unit whose interface needs one is rejected
# at planning time instead of receiving a fabricated signature.
OPAQUE_POINTEES = {"void", "FILE", "struct _IO_FILE", "_IO_FILE"}

RUST_KEYWORDS = {
    "as", "break", "const", "continue", "crate", "else", "enum", "extern",
    "false", "fn", "for", "if", "impl", "in", "let", "loop", "match",
    "mod", "move", "mut", "pub", "ref", "return", "self", "Self",
    "static", "struct", "super", "trait", "true", "type", "unsafe", "use",
    "where", "while", "async", "await", "dyn", "abstract", "become", "box",
    "do", "final", "macro", "override", "priv", "typeof", "unsized",
    "virtual", "yield", "try",
}


QUALIFIERS = re.compile(r"\b(?:const|restrict|__restrict__|__restrict|volatile)\b")


def rust_type(c_type: str) -> str:
    normalized = " ".join(QUALIFIERS.sub(" ", c_type).replace("*", "").split())
    struct_match = re.fullmatch(r"struct\s+([A-Za-z_]\w*)", normalized)
    if struct_match:
        return struct_match.group(1)
    return C_TO_RUST.get(normalized, re.sub(r"\W+", "_", normalized).strip("_") or "()")


def split_pointer(c_type: str) -> tuple[str, int, bool]:
    """Return (base type, pointer depth, pointee is const) for a C type."""
    depth = c_type.count("*")
    head = c_type.split("*", 1)[0]
    base_const = bool(re.search(r"\bconst\b", head))
    base = " ".join(QUALIFIERS.sub(" ", head).split())
    return base, depth, base_const


def is_char_type(base: str) -> bool:
    return base in {"char", "signed char", "unsigned char"}


def struct_name(base: str) -> str | None:
    match = re.fullmatch(r"struct\s+([A-Za-z_]\w*)", base)
    return match.group(1) if match else None


def mappable_struct_names(structs) -> set[str]:
    """Structs whose every field maps to a scalar or fixed scalar array."""
    names = set()
    for item in structs or []:
        if item.fields and all(
            _field_is_scalar(field["type"]) for field in item.fields
        ):
            names.add(item.name)
    return names


def projectable_struct_names(structs) -> set[str]:
    """Structs with at least one scalar field (pointer fields are projected out)."""
    return {
        item.name for item in structs or []
        if any(_field_is_scalar(field["type"]) for field in item.fields)
    }


def projection_issue(
    function: FunctionInfo,
    parameter: str,
    struct,
    functions: dict[str, FunctionInfo] | None = None,
    _seen: frozenset = frozenset(),
) -> str | None:
    """Why `parameter` cannot be passed as a scalar-field projection of `struct`.

    The projection is sound for this unit only if every use of the pointer is
    a scalar-field access, a NULL/truth test, or a bare argument to another
    project function whose matching parameter is itself projection-safe. The
    pointer is never stored, compared with another pointer, or used to take a
    field address.
    """
    scalar_fields = {
        field["name"] for field in struct.fields if _field_is_scalar(field["type"])
    }
    opening = function.body.find("{")
    body = function.body[opening:] if opening >= 0 else function.body
    body = re.sub(r"/\*.*?\*/", " ", body, flags=re.DOTALL)
    body = re.sub(r"//[^\n]*", " ", body)
    body = re.sub(r'"(?:\\.|[^"\\])*"', '""', body)
    name = re.escape(parameter)
    for match in re.finditer(rf"(?<![\w.]){name}\b", body):
        before = body[:match.start()].rstrip()
        after = body[match.end():]
        if before.endswith("->") or before.endswith("."):
            continue
        access = re.match(r"\s*->\s*(\w+)", after)
        if access:
            if access.group(1) not in scalar_fields:
                return f"accesses non-scalar field `{access.group(1)}` of `{struct.name}`"
            if before.endswith("&"):
                return f"takes the address of field `{access.group(1)}`"
            continue
        if re.match(r"\s*(?:==|!=)\s*(?:NULL|0)\b", after) or re.search(
            r"(?:\bNULL|\b0)\s*(?:==|!=)\s*$", before
        ):
            continue
        if before.endswith("!") and not before.endswith("!="):
            continue
        call = _enclosing_call(body, match.start())
        bare_argument = re.match(r"\s*[,)]", after) is not None
        truth_context = (re.match(r"\s*(?:\)|&&|\|\||\?)", after) and (
            re.search(r"(?:&&|\|\||\?|\(|!)\s*$", before)
        )) or (
            # `return p ? p->n : 0;` / `x = p ? ... : ...;`: a NULL test, not a use.
            re.match(r"\s*\?", after) and re.search(r"(?:\breturn|[^=!<>]=|:)\s*$", before)
        )
        if truth_context and (call is None or call[0] in {"if", "while", "assert"}):
            continue
        if call and bare_argument and functions and call[0] in functions:
            issue = _callee_projection_issue(
                functions[call[0]], call[1], struct, functions, _seen | {function.name},
            )
            if issue is None:
                continue
            return f"passes `{parameter}` to `{call[0]}`, which {issue}"
        return f"pointer `{parameter}` escapes (passed, stored, or compared)"
    return None


def _enclosing_call(body: str, position: int) -> tuple[str, int] | None:
    """(callee, argument index) of the call whose parentheses contain position."""
    depth, commas = 0, 0
    for index in range(position - 1, -1, -1):
        char = body[index]
        if char in ")]":
            depth += 1
        elif char in "([":
            if depth == 0:
                if char == "[":
                    return None
                callee = re.search(r"(\w+)\s*$", body[:index])
                return (callee.group(1), commas) if callee else None
            depth -= 1
        elif char == "," and depth == 0:
            commas += 1
        elif char in ";{}" and depth == 0:
            return None
    return None


def _callee_projection_issue(callee, index, struct, functions, seen) -> str | None:
    if callee.name in seen:
        return None
    if index >= len(callee.parameters):
        return "is variadic or takes fewer parameters"
    parameter = callee.parameters[index]
    base, depth, _ = split_pointer(parameter.c_type)
    if depth != 1 or struct_name(base) != struct.name:
        return f"does not take `{struct.name} *` at that position"
    return projection_issue(callee, parameter.name, struct, functions, seen)


def struct_field_rust_type(c_type: str) -> str | None:
    array = re.fullmatch(r"(.+?)\s*\[(\d+)\]", c_type.strip())
    if array:
        element = _scalar(array.group(1))
        if element is None:
            return None
        if element == "i8":
            element = "u8"
        return f"[{element}; {array.group(2)}]"
    if "*" in c_type:
        # A `char *` field is an owned string; NULL maps to None.
        base, depth, _ = split_pointer(c_type)
        return STRING_FIELD if depth == 1 and base == "char" else None
    return _scalar(c_type)


STRING_FIELD = "Option<String>"


def _field_is_scalar(c_type: str) -> bool:
    return struct_field_rust_type(c_type) is not None


def _scalar(c_type: str) -> str | None:
    base = " ".join(QUALIFIERS.sub(" ", c_type).split())
    if base.startswith("enum "):
        return "i32"
    mapped = C_TO_RUST.get(base)
    return mapped if mapped in SCALAR_RUST_TYPES else None


def crate_name(project_name: str) -> str:
    """A valid Cargo package name (`list.c` -> `list_c`), the same for every configuration."""
    name = re.sub(r"\W", "_", project_name).lower()
    return name if name and not name[0].isdigit() else f"c_{name}"


def call_interface(signature: str) -> str:
    """What a caller depends on: the function's name, parameter types and return
    type. Lifetimes, parameter names and `mut` on a parameter do not matter, and
    a translation is not refused for them, whichever configuration wrote it."""
    text = re.sub(r"'[A-Za-z_]\w*\s*,?", "", signature)
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"\s*([(),:<>&\[\];])\s*", r"\1", text).replace("<>", "")
    text = re.sub(r"([(,])(?:mut )?(?:r#)?\w+:(?!:)", r"\1", text)
    return text.replace(",)", ")").replace("->()", "").replace("fn r#", "fn ")


def rust_identifier(name: str) -> str:
    if name in {"self", "Self", "super", "crate"}:
        return f"{name}_"  # these cannot be raw identifiers
    return f"r#{name}" if name in RUST_KEYWORDS else name


def generate_signature(
    function: FunctionInfo,
    use_safe_signatures: bool = True,
    structs=None,
) -> str:
    return plan_signature(function, use_safe_signatures, structs)[0]


def plan_signature(
    function: FunctionInfo,
    use_safe_signatures: bool = True,
    structs=None,
    functions: dict[str, FunctionInfo] | None = None,
    handles: HandleAnalysis | None = None,
) -> tuple[str, list[str]]:
    """Plan a safe Rust signature and report every type it cannot map.

    An issue means the planner has no safe, harnessable Rust type for that
    part of the interface; callers must reject the unit rather than use the
    returned (best-effort) signature.
    """
    if not use_safe_signatures:
        return generate_raw_signature(function), []
    known_structs = (
        mappable_struct_names(structs) if structs is not None else None
    )
    projectable = projectable_struct_names(structs) if structs is not None else set()
    struct_by_name = {item.name: item for item in structs or []}
    issues: list[str] = []
    fact_by_name = {fact.variable: fact for fact in function.pointer_facts}
    c_string_parameters = {
        variable
        for idiom in function.idioms
        if idiom.idiom_type == "c_string"
        for variable in idiom.variables
    }
    output = []
    output_types = []
    has_error_code = any(item.idiom_type == "error_code_return" for item in function.idioms)
    has_boolean_int = any(item.idiom_type == "boolean_int" for item in function.idioms)
    role = handles.roles.get(function.name, "") if handles else ""
    handle_kinds = handles.handle_params.get(function.name, {}) if role else {}
    borrow_mut = role == "borrower" and _borrow_is_mutable(function, handles, functions)
    for parameter in function.parameters:
        fact = fact_by_name.get(parameter.name)
        if parameter.name in handle_kinds:
            planned = _handle_parameter(
                function, parameter, handle_kinds[parameter.name], fact, borrow_mut,
            )
            if planned:
                output.append(planned)
            continue
        array = pointer_to_array_dims(parameter.c_type)
        if array is not None and fact is not None and fact.usage_kind == "array_reference":
            element = _scalar(array[0])
            if element is None:
                issues.append(f"{rust_identifier(parameter.name)}: array element `{array[0]}` has no planned safe type")
                continue
            nested = element
            for size in reversed(array[1]):
                nested = f"[{nested}; {size}]"
            mutable = "&" if re.search(r"\bconst\b", parameter.c_type) else "&mut "
            output.append(f"{rust_identifier(parameter.name)}: {mutable}{nested}")
            continue
        kind = fact.usage_kind if fact else None
        if kind == "callback_context":
            continue
        if kind == "callback":
            closure, issue = _closure_type(parameter.c_type, known_structs)
            if issue:
                issues.append(f"{rust_identifier(parameter.name)}: {issue}")
            else:
                output.append(f"{rust_identifier(parameter.name)}: {closure}")
            continue
        pointee, depth, _ = split_pointer(parameter.c_type)
        if parameter.array_length is not None:
            depth = max(depth, 1)
        base = rust_type(parameter.c_type)
        if kind == "string_cursor_ref":
            output.append(f"{rust_identifier(parameter.name)}: &mut &str")
            continue
        if depth > 1:
            issues.append(f"{rust_identifier(parameter.name)}: pointer-to-pointer has no planned safe type")
        elif depth == 1 and pointee in OPAQUE_POINTEES:
            issues.append(f"{rust_identifier(parameter.name)}: opaque pointee `{pointee}` has no planned safe type")
        elif depth == 1 and kind not in {"pointer_length_array", "fixed_size_array"}:
            issue = _pointee_issue(pointee, known_structs, parameter, c_string_parameters, kind)
            name = struct_name(pointee)
            if issue and name in projectable:
                issue = projection_issue(
                    function, parameter.name, struct_by_name[name], functions,
                )
            if issue:
                issues.append(f"{rust_identifier(parameter.name)}: {issue}")
        elif depth == 0:
            issue = _value_issue(pointee, known_structs)
            if issue:
                issues.append(f"{rust_identifier(parameter.name)}: {issue}")
        string_like = (
            depth == 1
            and is_char_type(pointee)
            and parameter.is_const
            and kind not in {"pointer_length_array", "fixed_size_array"}
        )
        sized = kind in {"pointer_length_array", "fixed_size_array"}
        if kind == "mutable_c_string":
            output.append(f"{rust_identifier(parameter.name)}: &mut String")
        elif kind == "nullable_c_string":
            output.append(f"{rust_identifier(parameter.name)}: Option<&str>")
        elif kind == "c_string_cursor" and not parameter.is_const:
            output.append(f"{rust_identifier(parameter.name)}: &str")
        elif (parameter.name in c_string_parameters and parameter.is_const and not sized) or (
            string_like and kind != "nullable_pointer"
        ):
            output.append(f"{rust_identifier(parameter.name)}: &str")
        elif string_like and kind == "nullable_pointer":
            output.append(f"{rust_identifier(parameter.name)}: Option<&str>")
        elif kind == "pointer_length_array":
            mutable = "&mut " if _indexed_parameter_is_written(
                function.body, parameter.name
            ) else "&"
            element = "u8" if is_char_type(pointee) else base
            output.append(f"{rust_identifier(parameter.name)}: {mutable}[{element}]")
        elif kind == "fixed_size_array":
            mutable = "&mut " if _indexed_parameter_is_written(
                function.body, parameter.name
            ) else "&"
            output.append(
                f"{rust_identifier(parameter.name)}: {mutable}[{base}; {parameter.array_length}]"
            )
        elif kind == "output_parameter":
            if function.return_type.strip() != "void" or _is_direct_output(parameter.name, function):
                output_types.append(base)
            else:
                output.append(f"{rust_identifier(parameter.name)}: &mut {base}")
        elif kind == "nullable_pointer":
            mutable = "&mut " if not parameter.is_const else "&"
            output.append(f"{rust_identifier(parameter.name)}: Option<{mutable}{base}>")
        elif parameter.is_pointer:
            mutable = "&mut " if not parameter.is_const else "&"
            output.append(f"{rust_identifier(parameter.name)}: {mutable}{base}")
        elif _is_consumed_length(parameter.name, function):
            continue
        else:
            output.append(f"{rust_identifier(parameter.name)}: {base}")
    return_type, return_issue = _return_type(function, known_structs)
    if role in {"constructor", "borrower", "initializer"}:
        return_type, return_issue = _handle_return(function, role, borrow_mut, handle_kinds), None
        if role == "initializer":
            has_error_code = has_boolean_int = False
    if return_issue:
        issues.append(f"return: {return_issue}")
    if has_boolean_int and function.return_type.strip() in {
        "int", "unsigned int", "long", "short",
    }:
        return_type = "bool"
    if output_types:
        migrated = output_types[0] if len(output_types) == 1 else f"({', '.join(output_types)})"
        if has_error_code:
            return_type = f"Result<{migrated}, i32>"
        elif function.return_type.strip() != "void":
            # Keep the C return value: dropping it silently loses behavior.
            return_type = f"({return_type}, {', '.join(output_types)})"
        else:
            return_type = migrated
    elif has_error_code and _is_integer_c_type(function.return_type):
        return_type = f"Result<{return_type}, i32>"
    signature = (
        f"pub fn {rust_identifier(function.name)}"
        f"({', '.join(output)}) -> {return_type}"
    )
    return signature, issues


def _nullable(function: FunctionInfo, name: str) -> bool:
    """The C body tests the pointer for NULL (`!p`, `p == NULL`, `p &&`, `p ?`)."""
    escaped = re.escape(name)
    body = function.body[function.body.find("{"):]
    return bool(re.search(
        rf"!\s*{escaped}\b(?!\s*->)|\b{escaped}\s*[=!]=\s*(?:NULL|0)\b|(?:NULL|0)\s*[=!]=\s*{escaped}\b"
        rf"|\b{escaped}\s*(?:&&|\|\||\?)|(?:\bif|\bwhile)\s*\(\s*{escaped}\s*\)",
        body,
    ))


def _handle_parameter(function, parameter, kind, fact, borrow_mut) -> str | None:
    """Spec section 1: a handle parameter by what the C body does with it."""
    name, base = rust_identifier(parameter.name), rust_type(parameter.c_type)
    if kind == "init":
        return None
    if kind in {"free", "consume"}:
        return f"{name}: Box<{base}>"
    mutable = kind == "write" or borrow_mut
    reference = f"&mut {base}" if mutable else f"&{base}"
    if _nullable(function, parameter.name) or (fact and fact.usage_kind == "nullable_pointer"):
        return f"{name}: Option<{reference}>"
    return f"{name}: {reference}"


def _borrow_is_mutable(function, handles, functions) -> bool:
    """A borrow is `&mut` when the library can mutate what it hands out."""
    from ..analysis.handle_types import pointee_struct

    returned = pointee_struct(function.return_type)
    for other, kinds in handles.handle_params.items():
        if handles.roles.get(other) != "mutator" or functions is None or other not in functions:
            continue
        for parameter in functions[other].parameters:
            if kinds.get(parameter.name) == "write" and pointee_struct(parameter.c_type) == returned:
                return True
    return False


def _handle_return(function, role, borrow_mut, handle_kinds) -> str:
    base = rust_type(function.return_type)
    if role == "constructor":
        return f"Option<Box<{base}>>"
    if role == "borrower":
        return f"Option<&mut {base}>" if borrow_mut else f"Option<&{base}>"
    # initializer: the caller-storage struct becomes the return value
    param = next(item for item in function.parameters if handle_kinds.get(item.name) == "init")
    target = rust_type(param.c_type)
    if function.return_type.strip() == "void":
        return target
    return f"Result<{target}, {rust_type(function.return_type)}>"


def _closure_type(c_type: str, known_structs) -> tuple[str, str | None]:
    """`void (*)(char, void *, size_t)` -> `&mut dyn FnMut(i8, usize)`; the
    `void *` context slots are captured by the closure instead."""
    parsed = callback_signature(c_type)
    if parsed is None:
        return "", "function pointer type could not be parsed"
    returns, params = parsed
    rust_params = []
    for item in params:
        if is_context_type(item):
            continue
        pointee, depth, _ = split_pointer(item)
        if depth or _scalar(pointee) is None:
            return "", f"callback parameter `{item}` has no planned safe type"
        rust_params.append(rust_type(item))
    pointee, depth, _ = split_pointer(returns)
    if depth or (returns != "void" and _scalar(pointee) is None):
        return "", f"callback return `{returns}` has no planned safe type"
    tail = "" if returns == "void" else f" -> {rust_type(returns)}"
    return f"&mut dyn FnMut({', '.join(rust_params)}){tail}", None


def _pointee_issue(pointee, known_structs, parameter, c_string_parameters, kind) -> str | None:
    if is_char_type(pointee):
        if kind in {"mutable_c_string", "nullable_c_string", "c_string_cursor"}:
            return None
        if parameter.is_const or parameter.name in c_string_parameters:
            return None
        if kind == "output_parameter":
            return None
        return "mutable C string without a length has no planned safe type"
    return _value_issue(pointee, known_structs)


def _value_issue(base: str, known_structs) -> str | None:
    if base.startswith("enum ") or _scalar(base) is not None or base == "void":
        return None
    name = struct_name(base)
    if name is not None:
        if known_structs is None or name in known_structs:
            return None
        return f"struct `{name}` has pointer or non-scalar fields with unresolved ownership"
    if "(" in base:
        return "function pointer has no planned safe type"
    if known_structs is None:
        return None
    return f"type `{base}` has no planned safe mapping"


def _return_type(function: FunctionInfo, known_structs) -> tuple[str, str | None]:
    c_type = function.return_type.strip()
    pointee, depth, _ = split_pointer(c_type)
    allocates = any(
        item.idiom_type == "manual_allocation" for item in function.idioms
    )
    if depth == 0:
        return rust_type(c_type), _value_issue(pointee, known_structs)
    if depth > 1 or pointee in OPAQUE_POINTEES:
        return rust_type(c_type), "returned pointer has no planned safe type"
    if is_char_type(pointee):
        # NULL maps to None; a returned string is copied into an owned String.
        return "Option<String>", None
    if _is_vec_allocation(function):
        return f"Vec<{rust_type(c_type)}>", None
    if allocates:
        issue = _value_issue(pointee, known_structs)
        return f"Box<{rust_type(c_type)}>", issue
    return (
        rust_type(c_type),
        "returned pointer aliases caller-owned data; lifetime is not planned",
    )


def _is_integer_c_type(c_type: str) -> bool:
    mapped = _scalar(c_type)
    return mapped is not None and mapped not in {"f32", "f64", "bool"}


def generate_raw_signature(function: FunctionInfo) -> str:
    parameters = []
    for parameter in function.parameters:
        base = rust_type(parameter.c_type)
        if parameter.is_pointer:
            pointer = "*const" if parameter.is_const else "*mut"
            parameters.append(f"{rust_identifier(parameter.name)}: {pointer} {base}")
        else:
            parameters.append(f"{rust_identifier(parameter.name)}: {base}")
    return_type = rust_type(function.return_type)
    if "*" in function.return_type:
        return_type = f"*mut {return_type}"
    return (
        f"pub fn {rust_identifier(function.name)}"
        f"({', '.join(parameters)}) -> {return_type}"
    )


def _is_consumed_length(name: str, function: FunctionInfo) -> bool:
    return any(
        fact.usage_kind == "pointer_length_array" and fact.length in (name, None)
        for fact in function.pointer_facts
    ) and bool(re.search(r"(?:len|length|size|count|n)$", name, re.I))


def _indexed_parameter_is_written(body: str, name: str) -> bool:
    escaped = re.escape(name)
    return re.search(
        rf"\b{escaped}\s*\[[^\]]+\]\s*(?:[+\-*/%&|^]|<<|>>)?=(?!=)|\b{escaped}\s*\[[^\]]+\]\s*(?:\+\+|--)"
        rf"|\bmem(?:cpy|move|set)\s*\(\s*(?:\([^)]*\)\s*)?{escaped}\s*,",
        body,
    ) is not None


def _is_direct_output(name: str, function: FunctionInfo) -> bool:
    escaped = re.escape(name)
    return (
        re.search(rf"\*\s*{escaped}\s*=", function.body) is not None
        and re.search(rf"\*\s*{escaped}\s*(?:[+\-*/]=|\+\+|--)", function.body) is None
    )


def _is_vec_allocation(function: FunctionInfo) -> bool:
    return (
        "*" in function.return_type
        and any(item.idiom_type == "manual_allocation" for item in function.idioms)
        and re.search(r"\b(?:malloc|calloc)\s*\([^;]*(?:len|length|size|count|n)\b", function.body)
        is not None
        and re.search(r"\b[A-Za-z_]\w*\s*\[\s*[A-Za-z_]\w*\s*\]\s*=", function.body)
        is not None
    )
