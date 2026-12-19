from __future__ import annotations

import json
import re
from pathlib import Path

from ..models import (
    CAnalysis, FunctionInfo, GlobalInfo, ParameterInfo, ProjectInfo, StructInfo,
)
from .idiom_detector import detect_idioms
from .pointer_classifier import (
    classify_pointers, resolve_c_strings, resolve_callbacks, resolve_passed_pointers,
    resolve_read_cursors,
)

try:
    from clang import cindex
except ImportError:  # pragma: no cover - optional dependency
    cindex = None


def analyze_c_project(project: ProjectInfo) -> CAnalysis:
    if cindex is not None:
        try:
            return _analyze_with_clang(project)
        except Exception as error:
            fallback = _analyze_fallback(project)
            fallback.analysis_backend_reason = f"libclang unavailable at runtime: {error}"
            fallback.diagnostics.insert(0, fallback.analysis_backend_reason)
            return fallback
    fallback = _analyze_fallback(project)
    fallback.analysis_backend_reason = "Python clang bindings are not installed"
    fallback.diagnostics.insert(0, fallback.analysis_backend_reason)
    return fallback


def _analyze_with_clang(project: ProjectInfo) -> CAnalysis:
    arguments = _compile_arguments(project)
    analysis = CAnalysis(analysis_backend="libclang")
    index = cindex.Index.create()
    for file_name in project.c_files:
        args = arguments.get(str(Path(file_name).resolve()), [])
        unit = index.parse(file_name, args=args)
        analysis.diagnostics.extend(str(item) for item in unit.diagnostics)
        # Raw bytes: libclang offsets are byte offsets into the file as stored
        # (text mode would drop the \r of CRLF files and shift every offset).
        source = Path(file_name).read_bytes()
        _walk_clang(
            unit.cursor, Path(file_name), source, analysis,
            project_root=Path(project.root),
        )
    _enrich_functions(analysis.functions)
    mark_written_globals(analysis)
    return analysis


def _compile_arguments(project: ProjectInfo) -> dict[str, list[str]]:
    if not project.compile_commands:
        return {}
    data = json.loads(Path(project.compile_commands).read_text(encoding="utf-8"))
    result = {}
    for item in data:
        args = list(item.get("arguments", []))
        if not args and item.get("command"):
            import shlex
            args = shlex.split(item["command"])
        if args:
            args = args[1:]
        result[str(Path(item["file"]).resolve())] = [
            arg for arg in args if arg not in {"-c", item["file"]}
            and not arg.startswith("-o")
        ]
    return result


def _walk_clang(
    cursor,
    file_path: Path,
    source: bytes,
    analysis: CAnalysis,
    project_root: Path | None = None,
) -> None:
    kinds = cindex.CursorKind
    known_structs = {item.name for item in analysis.structs}
    for child in cursor.get_children():
        location = child.location
        if not location.file:
            continue
        declared_in = Path(location.file.name).resolve()
        if declared_in != file_path.resolve():
            # Struct definitions in the project's own headers (csv.h, cJSON.h)
            # describe the types the translated functions use.
            if (
                child.kind == kinds.STRUCT_DECL
                and child.is_definition()
                and child.spelling
                and child.spelling not in known_structs
                and project_root is not None
                and declared_in.is_relative_to(project_root.resolve())
            ):
                analysis.structs.append(_clang_struct(child, declared_in))
                known_structs.add(child.spelling)
            continue
        if child.kind == kinds.FUNCTION_DECL and child.is_definition():
            start, end = child.extent.start, child.extent.end
            body = _source_extent(source, start.offset, end.offset)
            arguments = list(child.get_arguments())
            params = [_clang_parameter(argument, body) for argument in arguments]
            for parameter, argument in zip(params, arguments):
                # Plain `char *` stays a string: `s[0]` does not make it a 1-byte array.
                pointee = re.sub(r"\bconst\b|\bvolatile\b|\*", " ", parameter.c_type).split()
                if parameter.is_pointer and parameter.array_length is None and pointee != ["char"]:
                    parameter.array_length = _inferred_extent(child, argument)
                if _is_const_char_pointer_pointer(argument.type):
                    parameter.cursor_calls = _cursor_calls(child, argument)
            calls = sorted({
                node.spelling for node in _descendants(child)
                if node.kind == kinds.CALL_EXPR and node.spelling
            })
            analysis.functions.append(FunctionInfo(
                name=child.spelling,
                return_type=child.result_type.get_canonical().spelling,
                parameters=params,
                body=body,
                file=str(file_path),
                start_line=start.line,
                end_line=end.line,
                calls=calls,
                is_static=child.linkage == cindex.LinkageKind.INTERNAL,
            ))
        elif (
            child.kind == kinds.STRUCT_DECL
            and child.is_definition()
            and child.spelling
            and child.spelling not in known_structs
        ):
            analysis.structs.append(_clang_struct(child, file_path))
            known_structs.add(child.spelling)
        elif child.kind == kinds.VAR_DECL and child.semantic_parent.kind == kinds.TRANSLATION_UNIT:
            canonical = child.type.get_canonical()
            const = canonical.is_const_qualified() or (
                # `const T table[]`: the array type itself is not const-qualified.
                canonical.kind in {cindex.TypeKind.CONSTANTARRAY, cindex.TypeKind.INCOMPLETEARRAY}
                and canonical.element_type.is_const_qualified()
            )
            analysis.globals.append(GlobalInfo(
                name=child.spelling,
                c_type=child.type.spelling,
                mutable=not const,
                file=str(file_path),
                line=location.line,
                allocator_hook=_allocator_hook(child, canonical),
            ))


ALLOCATORS = {"malloc", "calloc", "realloc", "free"}


def _allocator_hook(cursor, canonical) -> str | None:
    """`static Malloc_Fn hook = malloc;` names the allocator it stands for."""
    if canonical.kind != cindex.TypeKind.POINTER:
        return None
    if canonical.get_pointee().kind not in {
        cindex.TypeKind.FUNCTIONPROTO, cindex.TypeKind.FUNCTIONNOPROTO,
    }:
        return None
    for node in _descendants(cursor):
        if node.kind == cindex.CursorKind.DECL_REF_EXPR and node.spelling in ALLOCATORS:
            return node.spelling
    return None


def _clang_struct(cursor, file_path: Path) -> StructInfo:
    fields = [
        {"name": field.spelling, "type": field.type.get_canonical().spelling}
        for field in cursor.get_children()
        if field.kind == cindex.CursorKind.FIELD_DECL
    ]
    return StructInfo(cursor.spelling, fields, str(file_path), cursor.location.line)


def _descendants(cursor):
    for child in cursor.get_children():
        yield child
        yield from _descendants(child)


def _clang_parameter(argument, function_source: str) -> ParameterInfo:
    original = argument.type
    canonical = argument.type.get_canonical()
    array_kinds = {
        cindex.TypeKind.CONSTANTARRAY,
        cindex.TypeKind.INCOMPLETEARRAY,
        cindex.TypeKind.VARIABLEARRAY,
        cindex.TypeKind.DEPENDENTSIZEDARRAY,
    }
    is_array = canonical.kind in array_kinds
    is_pointer = canonical.kind == cindex.TypeKind.POINTER or is_array
    if canonical.kind == cindex.TypeKind.POINTER:
        pointee = original.get_pointee()
        c_type = canonical.spelling
        is_const = pointee.is_const_qualified()
    elif is_array:
        # The canonical type: a typedef'd array (va_list) has no element type.
        element = canonical.element_type
        is_const = (
            element.is_const_qualified()
            or _parameter_declared_const(
                function_source,
                argument.spelling,
            )
        )
        base = canonical.element_type.spelling
        c_type = f"{'const ' if is_const else ''}{base} *"
    else:
        c_type = canonical.spelling
        is_const = canonical.is_const_qualified()
    return ParameterInfo(
        name=argument.spelling,
        c_type=c_type,
        is_pointer=is_pointer,
        is_const=is_const,
        array_length=_parameter_array_length(
            function_source,
            argument.spelling,
        ),
    )


MEM_FUNCTIONS = {"memcpy", "memmove", "memset", "memcmp"}


def _inferred_extent(function, parameter) -> int | None:
    """Bytes a pointer parameter is accessed through, when every use is a
    subscript bounded by a constant (`buf[i]` under `for (i = 0; i < 16; ...)`,
    `buf[3]`) or a mem* call with a constant size (`memcpy(d, buf, 16)`).
    Any other use (arithmetic, passing on, storing) gives None."""
    kinds = cindex.CursorKind
    target = parameter.hash
    loops: dict[int, int] = {}  # loop variable decl hash -> largest index
    for node in function.walk_preorder():
        if node.kind == kinds.FOR_STMT:
            bound = _loop_bound(node)
            if bound:
                loops[bound[0]] = bound[1]
    extent, uses, accounted = 0, 0, 0
    for node in function.walk_preorder():
        if node.kind == kinds.DECL_REF_EXPR and node.referenced and node.referenced.hash == target:
            uses += 1
        elif node.kind == kinds.ARRAY_SUBSCRIPT_EXPR:
            children = list(node.get_children())
            if len(children) == 2 and _refers_to(children[0], target):
                index = _constant(children[1])
                if index is None:
                    ref = _strip(children[1])
                    if ref.kind == kinds.DECL_REF_EXPR and ref.referenced:
                        # shortcut: assumes the loop variable is not changed in the body.
                        index = loops.get(ref.referenced.hash)
                if index is None or index < 0:
                    return None
                extent, accounted = max(extent, index + 1), accounted + 1
        elif node.kind == kinds.CALL_EXPR and node.spelling in MEM_FUNCTIONS:
            args = list(node.get_arguments())
            hits = [arg for arg in args[:2] if _refers_to(arg, target)]
            if hits:
                size = _constant(args[2]) if len(args) == 3 else None
                if size is None or size <= 0:
                    return None
                extent, accounted = max(extent, size), accounted + len(hits)
    return extent if uses and uses == accounted else None


def _is_const_char_pointer_pointer(c_type) -> bool:
    canonical = c_type.get_canonical()
    if canonical.kind != cindex.TypeKind.POINTER:
        return False
    inner = canonical.get_pointee()
    if inner.kind != cindex.TypeKind.POINTER:
        return False
    char = inner.get_pointee()
    return char.kind in {cindex.TypeKind.CHAR_S, cindex.TypeKind.CHAR_U} and char.is_const_qualified()


_ADDRESS_OF, _DEREF = 5, 6  # CXUnaryOperatorKind values
_UNARY_KIND = None


def _unary_kind(node) -> int:
    global _UNARY_KIND
    if _UNARY_KIND is None:
        import ctypes
        _UNARY_KIND = cindex.conf.lib.clang_getCursorUnaryOperatorKind
        _UNARY_KIND.argtypes = [cindex.Cursor]
        _UNARY_KIND.restype = ctypes.c_int
    return _UNARY_KIND(node)


def _cursor_calls(function, parameter) -> list[str] | None:
    """For `const char **p` used only as a cursor into one string, the
    `callee:index` calls `p` is handed on to (possibly none); None for any
    other use or no use. Cursor uses (macros expanded): `**p`, `(*p)++`,
    `*p += n`, `*p = q`, and `*p` read as a value. Not: a cast of `*p`
    (dropping const), `&*p`, or `p` itself moved, compared, stored, indexed."""
    kinds = cindex.CursorKind
    transparent = {kinds.UNEXPOSED_EXPR, kinds.PAREN_EXPR}
    target, calls, uses, ok = parameter.hash, [], 0, True

    def above(chain, index):
        while index >= 0 and chain[index].kind in transparent:
            index -= 1
        return index

    def check(chain):
        """chain: ancestors of one `p` reference, outermost first."""
        nonlocal ok
        at = above(chain, len(chain) - 1)
        parent = chain[at] if at >= 0 else None
        if parent is not None and parent.kind == kinds.CALL_EXPR and parent.spelling:
            args = list(parent.get_arguments())
            index = next((i for i, arg in enumerate(args) if _refers_to(arg, target)), None)
            ok &= index is not None
            calls.append(f"{parent.spelling}:{index}")
            return
        if parent is None or parent.kind != kinds.UNARY_OPERATOR or _unary_kind(parent) != _DEREF:
            ok = False
            return
        at = above(chain, at - 1)
        outer = chain[at] if at >= 0 else None
        if outer is None:
            return
        if outer.kind == kinds.CSTYLE_CAST_EXPR or (
            outer.kind == kinds.UNARY_OPERATOR and _unary_kind(outer) == _ADDRESS_OF
        ) or (
            outer.kind == kinds.COMPOUND_ASSIGNMENT_OPERATOR
            and outer.binary_operator.name not in {"AddAssign", "SubAssign"}
        ):
            ok = False

    def visit(node, chain):
        nonlocal uses
        if node.kind == kinds.DECL_REF_EXPR and node.referenced and node.referenced.hash == target:
            uses += 1
            check(chain)
            return
        for child in node.get_children():
            visit(child, chain + [node])

    visit(function, [])
    return calls if ok and uses else None


def _loop_bound(loop) -> tuple[int, int] | None:
    """`for (...; v < N; ...)` -> (v, N - 1); `v <= N` -> (v, N)."""
    for part in loop.get_children():
        if part.kind != cindex.CursorKind.BINARY_OPERATOR:
            continue
        sides = list(part.get_children())
        operator = part.binary_operator.name
        if operator == "Assign":  # the init clause `i = 0`
            continue
        if len(sides) != 2 or operator not in {"LT", "LE"}:
            return None
        ref, bound = _strip(sides[0]), _constant(sides[1])
        if ref.kind != cindex.CursorKind.DECL_REF_EXPR or not ref.referenced or bound is None:
            return None
        return ref.referenced.hash, bound - 1 if operator == "LT" else bound
    return None


def _strip(node):
    """Skip implicit casts and parentheses around an expression."""
    while node.kind in {cindex.CursorKind.UNEXPOSED_EXPR, cindex.CursorKind.PAREN_EXPR,
                        cindex.CursorKind.CSTYLE_CAST_EXPR}:
        children = list(node.get_children())
        if len(children) != 1:
            break
        node = children[-1]
    return node


def _refers_to(node, target: int) -> bool:
    node = _strip(node)
    return (node.kind == cindex.CursorKind.DECL_REF_EXPR and node.referenced is not None
            and node.referenced.hash == target)


_EVALUATE = None


def _constant(node) -> int | None:
    """Integer value of a constant expression (macros already expanded), or None."""
    global _EVALUATE
    import ctypes
    lib = cindex.conf.lib
    if _EVALUATE is None:
        lib.clang_Cursor_Evaluate.argtypes = [cindex.Cursor]
        lib.clang_Cursor_Evaluate.restype = ctypes.c_void_p
        lib.clang_EvalResult_getKind.argtypes = [ctypes.c_void_p]
        lib.clang_EvalResult_getKind.restype = ctypes.c_int
        lib.clang_EvalResult_getAsLongLong.argtypes = [ctypes.c_void_p]
        lib.clang_EvalResult_getAsLongLong.restype = ctypes.c_longlong
        lib.clang_EvalResult_dispose.argtypes = [ctypes.c_void_p]
        _EVALUATE = lib.clang_Cursor_Evaluate
    if _strip(node).kind == cindex.CursorKind.DECL_REF_EXPR and \
            _strip(node).referenced.kind != cindex.CursorKind.ENUM_CONSTANT_DECL:
        return None  # a variable: clang would fold its initializer
    result = _EVALUATE(node)
    if not result:
        return None
    try:
        return lib.clang_EvalResult_getAsLongLong(result) if lib.clang_EvalResult_getKind(result) == 1 else None
    finally:
        lib.clang_EvalResult_dispose(result)


def _source_extent(source: bytes, start: int, end: int) -> str:
    return source[start:end].decode("utf-8", errors="replace").replace("\r\n", "\n")


def _analyze_fallback(project: ProjectInfo) -> CAnalysis:
    analysis = CAnalysis(
        analysis_backend="regex_fallback",
        analysis_backend_reason="Pattern-based fallback selected",
    )
    for file_name in project.c_files:
        path = Path(file_name)
        source = path.read_text(encoding="utf-8", errors="replace")
        analysis.functions.extend(_fallback_functions(path, source))
        analysis.structs.extend(_fallback_structs(path, source))
    _enrich_functions(analysis.functions)
    return analysis


FUNCTION_HEADER = re.compile(
    r"(?m)^[ \t]*(?!if\b|for\b|while\b|switch\b)"
    r"(?P<return>(?:[A-Za-z_]\w*[\s*]+)+?)"
    r"(?P<name>[A-Za-z_]\w*)\s*\((?P<params>[^;{}]*)\)\s*\{"
)


def _fallback_functions(path: Path, source: str) -> list[FunctionInfo]:
    functions = []
    for match in FUNCTION_HEADER.finditer(source):
        end = _matching_brace(source, source.find("{", match.start()))
        if end is None:
            continue
        params = _parse_parameters(match.group("params"))
        body = source[match.start():end + 1]
        calls = sorted({
            name for name in re.findall(r"\b([A-Za-z_]\w*)\s*\(", body)
            if name not in {"if", "for", "while", "switch", "sizeof", match.group("name")}
        })
        functions.append(FunctionInfo(
            name=match.group("name"),
            return_type=" ".join(match.group("return").split()),
            parameters=params,
            body=body,
            file=str(path),
            start_line=source.count("\n", 0, match.start()) + 1,
            end_line=source.count("\n", 0, end) + 1,
            calls=calls,
            is_static=_regex_is_static(match.group(0), match.group("name"), source),
        ))
    return functions


def _regex_is_static(header: str, name: str, source: str) -> bool:
    """`static` on the definition, or on an earlier declaration of `name`."""
    if re.match(r"\s*static\b", header):
        return True
    return re.search(rf"(?m)^[ \t]*static\b[^;{{}}()]*\b{re.escape(name)}\s*\([^;{{}}]*\)\s*;", source) is not None


def _matching_brace(source: str, opening: int) -> int | None:
    depth = 0
    for index in range(opening, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return index
    return None


def _parse_parameters(raw: str) -> list[ParameterInfo]:
    if not raw.strip() or raw.strip() == "void":
        return []
    parameters = []
    for item in raw.split(","):
        item = item.strip()
        match = re.search(r"([A-Za-z_]\w*)\s*(?:\[[^\]]*\])?$", item)
        if not match:
            continue
        name = match.group(1)
        c_type = item[:match.start(1)].strip()
        is_array = "[" in item
        parameters.append(ParameterInfo(
            name=name,
            c_type=(c_type + " *").strip() if is_array else c_type,
            is_pointer="*" in c_type or is_array,
            is_const=bool(re.search(r"\bconst\b", c_type)),
            array_length=_declared_array_length(item) if is_array else None,
        ))
    return parameters


def _parameter_array_length(function_source: str, name: str) -> int | None:
    opening = function_source.find("(")
    closing = function_source.find(")", opening + 1)
    if opening < 0 or closing < 0:
        return None
    parameters = function_source[opening + 1:closing]
    match = re.search(
        rf"\b{re.escape(name)}\s*\[\s*(\d+)\s*\]",
        parameters,
    )
    return int(match.group(1)) if match else None


def _parameter_declared_const(
    function_source: str,
    name: str,
) -> bool:
    opening = function_source.find("(")
    closing = function_source.find(")", opening + 1)
    if opening < 0 or closing < 0:
        return False
    parameters = function_source[opening + 1:closing]
    return re.search(
        rf"\bconst\b[^,)]*\b{re.escape(name)}\s*\[",
        parameters,
    ) is not None


def _declared_array_length(declaration: str) -> int | None:
    match = re.search(r"\[\s*(\d+)\s*\]\s*$", declaration)
    return int(match.group(1)) if match else None


def _fallback_structs(path: Path, source: str) -> list[StructInfo]:
    structs = []
    for match in re.finditer(r"\bstruct\s+([A-Za-z_]\w*)\s*\{([^}]*)\}", source, re.DOTALL):
        fields = []
        for declaration in match.group(2).split(";"):
            # The name may follow `*` (pointer fields) and carry an array suffix.
            field = re.search(
                r"(.+?[\s*])([A-Za-z_]\w*)\s*(\[[^\]]*\])?$", declaration.strip(),
            )
            if field:
                fields.append({
                    "name": field.group(2),
                    "type": field.group(1).strip() + (field.group(3) or "").replace(" ", ""),
                })
        structs.append(StructInfo(
            match.group(1), fields, str(path),
            source.count("\n", 0, match.start()) + 1,
        ))
    return structs


def _enrich_functions(functions: list[FunctionInfo]) -> None:
    for function in functions:
        function.pointer_facts = classify_pointers(function.parameters, function.body)
    resolve_callbacks(functions)
    resolve_c_strings(functions)
    resolve_read_cursors(functions)
    resolve_passed_pointers(functions)
    for function in functions:
        function.idioms = detect_idioms(function)


def mark_written_globals(analysis: CAnalysis) -> None:
    """Record whether any project function can change each global."""
    bodies = [_strip_comments_and_strings(item.body) for item in analysis.functions]
    for item in analysis.globals:
        pattern = global_write_pattern(item)
        item.written = any(pattern.search(body) for body in bodies)


def writes_global(function: FunctionInfo, item: GlobalInfo) -> bool:
    return global_write_pattern(item).search(
        _strip_comments_and_strings(function.body)
    ) is not None


def global_write_pattern(item: GlobalInfo) -> re.Pattern:
    """Conservative: assignment, ++/--, writes through `name[...]`, `name.f`,
    `name->f` or `*name`, taking its address, and passing an array or pointer
    global to a call all count as writes."""
    name = re.escape(item.name)
    lvalue = rf"(?<![\w.>]){name}\s*(?:\[[^\]]*\]|\.\w+|->\w+)*"
    patterns = [
        rf"{lvalue}\s*(?:[+\-*/%&|^]|<<|>>)?=(?!=)",
        rf"{lvalue}\s*(?:\+\+|--)",
        rf"(?:\+\+|--)\s*{lvalue}",
        rf"&\s*{lvalue}",
        rf"\*\s*{name}\b[^=;]*=(?!=)",
    ]
    if ("[" in item.c_type or "*" in item.c_type) and item.allocator_hook is None:
        # The callee may write through the array or pointer.
        patterns.append(rf"[(,]\s*(?:\([^)]*\)\s*)?{name}\s*[,)]")
    return re.compile("|".join(f"(?:{entry})" for entry in patterns))


def _strip_comments_and_strings(source: str) -> str:
    source = re.sub(r"/\*.*?\*/", " ", source, flags=re.DOTALL)
    source = re.sub(r"//[^\n]*", " ", source)
    return re.sub(r'"(?:\\.|[^"\\])*"', '""', source)
