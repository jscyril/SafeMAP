"""Library-built structs ("handles") and the role each function plays on them.

A handle type is a struct the per-function harness cannot build field by
field (it has a union, struct-pointer or function-pointer field) and that the
library itself produces: an allocating constructor returns it, an initializer
fills caller storage with it, or a borrower hands out a pointer into another
handle. Such units are tested through call sequences instead
(`safemap.validation.sequence_harness`). Everything here is derived from the
C bodies; nothing is per library.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..models import FunctionInfo, GlobalInfo, StructInfo
from ..translation.signature_generator import _field_is_scalar, split_pointer, struct_name
from .pointer_classifier import _body_only, _enclosing_call, _field_written, _strip_literals

ALLOCATORS = {"malloc", "calloc", "realloc"}
# Out of scope for sequences (spec): anything that touches files or streams.
FILE_IO = {
    "fopen", "fclose", "fread", "fwrite", "fgetc", "fgets", "fputc", "fputs",
    "fprintf", "fscanf", "fseek", "ftell", "rewind", "fflush", "open", "read",
    "write", "close", "remove", "rename",
}
ROLE_ORDER = ["destructor", "mutator", "borrower", "observer"]


@dataclass
class HandleAnalysis:
    types: set[str] = field(default_factory=set)
    # function -> "constructor" | "initializer" | "observer" | "borrower" | "mutator" | "destructor" | ""
    roles: dict[str, str] = field(default_factory=dict)
    # function -> {param: "read" | "write" | "free" | "consume" | "init"}
    handle_params: dict[str, dict[str, str]] = field(default_factory=dict)
    borrowed_from: dict[str, str] = field(default_factory=dict)


def pointee_struct(c_type: str) -> str | None:
    """`const struct val *` -> "val"; anything but a single pointer to a struct -> None."""
    if "(" in c_type or "[" in c_type:
        return None
    base, depth, _ = split_pointer(c_type)
    return struct_name(base) if depth == 1 else None


def find_handles(
    functions: list[FunctionInfo],
    structs: list[StructInfo],
    globals: list[GlobalInfo] | None = None,
) -> HandleAnalysis:
    by_name = {item.name: item for item in functions}
    struct_by_name = {item.name: item for item in structs}
    candidates = {
        item.name for item in structs
        if item.fields and not all(_field_is_scalar(f["type"]) for f in item.fields)
    }
    allocators = ALLOCATORS | {
        item.name for item in globals or [] if item.allocator_hook in ALLOCATORS
    }
    bodies = {item.name: _strip_literals(_body_only(item.body)) for item in functions}

    # Producers: functions returning a freshly allocated candidate pointer,
    # directly or through another producer (least fixed point).
    producers: set[str] = set()
    while True:
        added = {
            item.name for item in functions
            if item.name not in producers
            and pointee_struct(item.return_type) in candidates
            and _returns_fresh(bodies[item.name], allocators | producers)
        }
        if not added:
            break
        producers |= added

    initializers = {
        item.name: parameter.name
        for item in functions
        for parameter in _initialized(item, struct_by_name, candidates, bodies[item.name])
    }

    types = {pointee_struct(by_name[name].return_type) for name in producers}
    types |= {pointee_struct(_param(by_name[name], param).c_type) for name, param in initializers.items()}
    # Borrowers: a struct pointer returned from a field of the only handle
    # parameter; their pointee becomes a handle too (fixed point).
    borrowed_from: dict[str, str] = {}
    while True:
        before = (len(types), len(borrowed_from))
        for item in functions:
            if item.name in producers or item.name in borrowed_from:
                continue
            returned = pointee_struct(item.return_type)
            if returned not in candidates:
                continue
            handle_params = [p for p in item.parameters if pointee_struct(p.c_type) in types]
            if len(handle_params) != 1:
                continue
            source = handle_params[0].name
            if _returns_from(bodies[item.name], source, set(borrowed_from)):
                borrowed_from[item.name] = source
                types.add(returned)
        if (len(types), len(borrowed_from)) == before:
            break
    types.discard(None)

    io = set()
    while True:
        added = {
            item.name for item in functions
            if item.name not in io and set(item.calls) & (FILE_IO | io)
        }
        if not added:
            break
        io |= added

    # Parameter kinds.
    handle_params: dict[str, dict[str, str]] = {}
    for item in functions:
        kinds = {p.name: "" for p in item.parameters if pointee_struct(p.c_type) in types}
        if initializers.get(item.name) in kinds:
            kinds[initializers[item.name]] = "init"
        if kinds:
            handle_params[item.name] = kinds
    frees = {"free"} | {item.name for item in globals or [] if item.allocator_hook == "free"}
    _resolve_kinds(handle_params, by_name, bodies, frees)
    # A `const T *` cannot be written or stored through without a cast.
    for name, kinds in handle_params.items():
        for parameter, kind in kinds.items():
            if kind in {"write", "consume"} and split_pointer(_param(by_name[name], parameter).c_type)[2]:
                kinds[parameter] = "read"

    roles: dict[str, str] = {}
    for item in functions:
        kinds = handle_params.get(item.name, {})
        returns_handle = pointee_struct(item.return_type) in types
        if item.name in io or (returns_handle and kinds and item.name not in borrowed_from):
            # File I/O, or a new handle made from another one: not sequence-tested.
            roles[item.name] = ""
        elif item.name in producers and pointee_struct(item.return_type) in types and not kinds:
            roles[item.name] = "constructor"
        elif item.name in initializers and set(kinds.values()) == {"init"}:
            roles[item.name] = "initializer"
        elif kinds and all(kinds.values()) and "init" not in kinds.values():
            values = set(kinds.values())
            if "free" in values:
                roles[item.name] = "destructor"
            elif values & {"write", "consume"}:
                roles[item.name] = "mutator"
            elif item.name in borrowed_from:
                roles[item.name] = "borrower"
            else:
                roles[item.name] = "observer"
        else:
            roles[item.name] = ""
    return HandleAnalysis(
        types=types, roles=roles, handle_params=handle_params,
        borrowed_from={k: v for k, v in borrowed_from.items() if roles.get(k) == "borrower"},
    )


def _param(function: FunctionInfo, name: str):
    return next(item for item in function.parameters if item.name == name)


def _returns_fresh(body: str, sources: set[str]) -> bool:
    """Every non-NULL `return` gives a pointer obtained from one of `sources`."""
    if not sources:
        return False
    call = rf"(?:\([^()]*\)\s*)?(?:{'|'.join(map(re.escape, sorted(sources)))})\s*\("
    fresh = set(re.findall(rf"\b([A-Za-z_]\w*)\s*=\s*{call}", body))
    returns = re.findall(r"\breturn\b\s*([^;]*);", body)
    good = False
    for expression in returns:
        expression = expression.strip()
        while expression.startswith("(") and expression.endswith(")"):
            expression = expression[1:-1].strip()
        if expression in {"NULL", "0", "((void*)0)"}:
            continue
        if expression in fresh or re.match(call, expression):
            good = True
            continue
        return False
    return good


def _returns_from(body: str, source: str, borrowers: set[str]) -> bool:
    """Some `return` gives `source->field...` or a borrower called on `source`
    (also as either arm of `cond ? x : NULL`); every other return is NULL."""
    escaped = re.escape(source)
    path = rf"{escaped}\s*->\s*\w+(?:\s*\[[^\]]*\]|\s*(?:->|\.)\s*\w+)*"
    forwarded = (
        rf"(?:{'|'.join(map(re.escape, sorted(borrowers)))})\s*\((?:[^()]*,)?\s*{escaped}\s*[,)][^;]*"
        if borrowers else None
    )
    null = {"NULL", "0"}
    found = False
    for expression in re.findall(r"\breturn\b\s*([^;]*);", body):
        expression = expression.strip()
        ternary = re.fullmatch(r"([^?]*)\?([^:]*):(.*)", expression)
        arms = [a.strip() for a in ternary.groups()[1:]] if ternary else [expression]
        for arm in arms:
            if arm in null:
                continue
            if re.fullmatch(path, arm) or (forwarded and re.fullmatch(forwarded, arm)):
                found = True
                continue
            return False
    return found


def _initialized(function, struct_by_name, candidates, body):
    """`int init(T *out, ...)`: every field of `T` is written through `out`,
    nothing is read from it first, and the status return is scalar."""
    if split_pointer(function.return_type)[1] or function.return_type.strip() == "void":
        return []
    found = []
    for parameter in function.parameters:
        name = pointee_struct(parameter.c_type)
        if name not in candidates:
            continue
        escaped = re.escape(parameter.name)
        written = set(re.findall(
            rf"\b{escaped}\s*->\s*(\w+)(?:\s*\.\s*\w+)*\s*=(?!=)", body,
        ))
        uses = list(re.finditer(rf"\b{escaped}\b", body))
        only_writes = all(
            re.match(rf"{escaped}\s*->\s*\w+(?:\s*\.\s*\w+)*\s*=(?!=)", body[m.start():])
            for m in uses
        )
        fields = {item["name"] for item in struct_by_name[name].fields}
        if uses and only_writes and fields <= written:
            found.append(parameter)
    return found


def _resolve_kinds(handle_params, by_name, bodies, frees) -> None:
    """free > consume > write > read, raised through calls to project functions.

    A parameter passed bare to a project function takes the callee
    parameter's kind when that is stronger (least fixed point from the direct
    uses; a cycle that frees or stores shows it in one of its own bodies).
    """
    strength = {"read": 0, "write": 1, "consume": 2, "free": 3}
    direct: dict[tuple[str, str], str] = {}
    forwards: dict[tuple[str, str], list[tuple[str, int]]] = {}
    for function_name, kinds in handle_params.items():
        body = bodies[function_name]
        for parameter, kind in kinds.items():
            if kind == "init":
                continue
            escaped = re.escape(parameter)
            key = (function_name, parameter)
            calls = []
            local = "read"
            free_call = "|".join(map(re.escape, sorted(frees)))
            if re.search(rf"\b(?:{free_call})\s*\(\s*{escaped}\s*\)", body):
                local = "free"
            elif re.search(rf"(?:->\s*\w+|\.\s*\w+|\])\s*=\s*\(?\s*{escaped}\s*[;)]", body):
                local = "consume"
            elif _field_written(parameter, "{" + body):
                local = "write"
            for match in re.finditer(rf"\b{escaped}\b(?=\s*[,)])", body):
                if not re.search(r"[(,]\s*$", body[:match.start()]):
                    continue
                call = _enclosing_call(body, match.start())
                if call and call[0] in by_name and call[0] != function_name:
                    calls.append(call)
            direct[key], forwards[key] = local, calls
    resolved = dict(direct)
    while True:
        changed = False
        for key, calls in forwards.items():
            for callee, index in calls:
                target = by_name[callee]
                if index >= len(target.parameters):
                    continue
                other = resolved.get((callee, target.parameters[index].name))
                if other is None:
                    # Passed to a project function on a non-handle slot (void *, ...).
                    continue
                if strength.get(other, 0) > strength[resolved[key]]:
                    resolved[key] = other
                    changed = True
        if not changed:
            break
    # Freeing (or handing away) something a handle owns changes the handle.
    releasers = set(frees) | {
        name for (name, _), kind in resolved.items() if kind in {"free", "consume"}
    }
    release = "|".join(map(re.escape, sorted(releasers)))
    for (function_name, parameter), kind in resolved.items():
        if kind == "read" and re.search(
            rf"\b(?:{release})\s*\((?:[^()]*,)?\s*{re.escape(parameter)}\s*->", bodies[function_name],
        ):
            kind = "write"
        handle_params[function_name][parameter] = kind
