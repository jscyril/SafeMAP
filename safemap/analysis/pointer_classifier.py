from __future__ import annotations

import re

from ..models import ParameterInfo, PointerFact


def classify_pointers(
    parameters: list[ParameterInfo],
    body: str,
) -> list[PointerFact]:
    facts: list[PointerFact] = []
    parameter_names = {item.name for item in parameters}
    for parameter in parameters:
        if not parameter.is_pointer:
            continue
        name = re.escape(parameter.name)
        checks_null = bool(re.search(
            rf"(?:{name}\s*==\s*(?:NULL|0)|!\s*{name}\b|(?:NULL|0)\s*==\s*{name})",
            body,
        ))
        written = bool(re.search(rf"\*\s*{name}\s*(?:[+\-*/]?=|\+\+|--)", body))
        indexed = bool(re.search(rf"\b{name}\s*\[", body))
        arithmetic = bool(re.search(
            rf"\b{name}\s*(?:\+\+|--|\+|-(?!>))",
            body,
        ))
        freed = bool(re.search(rf"\bfree\s*\(\s*{name}\s*\)", body))
        allocated = bool(re.search(
            rf"\b{name}\s*=\s*(?:\([^)]*\)\s*)?(?:malloc|calloc|realloc)\s*\(",
            body,
        ))
        lengths = [
            candidate.name
            for candidate in parameters
            if candidate.name != parameter.name
            and not candidate.is_pointer
            and re.search(r"(?:len|length|size|count|n)$", candidate.name, re.I)
            and re.search(rf"\b{re.escape(candidate.name)}\b", body)
        ]
        # C convention `buf, len`: prefer the length right after the pointer.
        position = parameters.index(parameter)
        following = parameters[position + 1].name if position + 1 < len(parameters) else None
        length = following if following in lengths else (lengths[0] if lengths else None)
        string_cursor = (
            parameter.is_const
            and _is_char_pointer(parameter.c_type)
            and (arithmetic or indexed)
            and length is None
            and parameter.array_length is None
            and not _pointer_escapes(parameter.name, body)
        )
        if pointer_to_array_dims(parameter.c_type) is not None:
            if _pointer_escapes(parameter.name, body) or re.search(
                rf"\b{name}\s*(?:\+\+|--|[+-]\s*\w)", _body_only(body),
            ):
                kind = "unknown_raw_pointer"
                evidence = f"{parameter.name} points to an array but escapes or moves"
                confidence = 0.6
            else:
                kind = "array_reference"
                evidence = f"{parameter.name} points to a whole fixed-size array"
                confidence = 0.95
        elif parameter.array_length is not None and not (length and indexed) and (indexed or re.search(
            rf"\bmem(?:cpy|move|set|cmp)\s*\([^;]*\b{name}\b", body,
        )):
            kind = "fixed_size_array"
            evidence = (
                f"{parameter.name} is declared with fixed extent "
                f"{parameter.array_length} and indexed"
            )
            confidence = 0.97
        elif length and indexed:
            kind = "pointer_length_array"
            evidence = f"{parameter.name} is indexed and paired with {length}"
            confidence = 0.94
        elif checks_null:
            kind = "nullable_pointer"
            evidence = f"{parameter.name} is explicitly checked for null"
            confidence = 0.95
        elif string_cursor:
            kind = "c_string_cursor"
            evidence = f"{parameter.name} is a read-only C string scanned by index or increment"
            confidence = 0.85
        elif written and not indexed:
            kind = "output_parameter"
            evidence = f"{parameter.name} is written through"
            confidence = 0.88
        elif written:
            kind = "array_pointer"
            evidence = f"{parameter.name} is indexed and written without an inferred length"
            confidence = 0.72
        elif indexed:
            kind = "array_pointer"
            evidence = f"{parameter.name} is indexed without an inferred length"
            confidence = 0.72
        elif arithmetic:
            kind = "unknown_raw_pointer"
            evidence = f"{parameter.name} participates in pointer arithmetic"
            confidence = 0.98
        elif freed or allocated:
            kind = "owned_allocation"
            evidence = f"{parameter.name} participates in manual allocation"
            confidence = 0.9
        elif parameter.is_const:
            kind = "input_borrow"
            evidence = f"{parameter.name} is a const pointer"
            confidence = 0.75
        elif _only_field_access(parameter.name, body):
            if _field_written(parameter.name, body):
                kind = "mutable_borrow"
                evidence = f"{parameter.name} is only used through `->` and a field is written"
            else:
                kind = "input_borrow"
                evidence = f"{parameter.name} is only read through `->`"
            confidence = 0.85
        else:
            kind = "unknown_raw_pointer"
            evidence = f"No decisive ownership evidence for {parameter.name}"
            confidence = 0.4
        facts.append(PointerFact(
            variable=parameter.name,
            pointer_type=parameter.c_type,
            usage_kind=kind,
            evidence=evidence,
            confidence=confidence,
            length=length if kind == "pointer_length_array" else None,
        ))
        if freed:
            facts.append(PointerFact(
                variable=parameter.name,
                pointer_type=parameter.c_type,
                usage_kind="manual_free",
                evidence=f"free({parameter.name}) is called",
                confidence=0.99,
            ))
    for allocated_name in re.findall(
        r"\b([A-Za-z_]\w*)\s*=\s*(?:\([^)]*\)\s*)?(?:malloc|calloc|realloc)\s*\(",
        body,
    ):
        if allocated_name not in parameter_names:
            facts.append(PointerFact(
                variable=allocated_name,
                pointer_type="inferred pointer",
                usage_kind="owned_allocation",
                evidence=f"{allocated_name} receives a heap allocation",
                confidence=0.98,
            ))
    return facts


def _body_only(body: str) -> str:
    """The function body without its signature (parameters would count as uses)."""
    opening = body.find("{")
    return body[opening:] if opening >= 0 else body


def _only_field_access(name: str, body: str) -> bool:
    inner = _body_only(body)
    escaped = re.escape(name)
    if not re.search(rf"\b{escaped}\s*->", inner):
        return False
    rest = re.sub(rf"\b{escaped}\s*->\s*\w+", " ", inner)
    return re.search(rf"\b{escaped}\b", rest) is None


def _field_written(name: str, body: str) -> bool:
    escaped = re.escape(name)
    field = rf"\b{escaped}\s*->\s*\w+(?:\s*\[[^\]]*\]|\s*\.\s*\w+|\s*->\s*\w+)*"
    inner = _body_only(body)
    return bool(
        re.search(rf"{field}\s*(?:[+\-*/%&|^]|<<|>>)?=(?!=)", inner)
        or re.search(rf"{field}\s*(?:\+\+|--)", inner)
        or re.search(rf"(?:\+\+|--)\s*{field}", inner)
        or re.search(rf"&\s*{field}", inner)
    )


# Library functions that only read a `const char *` argument.
READ_ONLY_LIBC = {
    "strlen", "strcmp", "strncmp", "strchr", "strrchr", "strstr", "strspn",
    "strcspn", "strpbrk", "atoi", "atol", "atof", "strtol", "strtoul",
    "strtod", "printf", "puts", "fputs", "strcasecmp", "strncasecmp",
}
READ_KINDS = {"input_borrow", "c_string_cursor"}
WRITE_KINDS = {"mutable_borrow", "output_parameter"}


def resolve_passed_pointers(functions) -> None:
    """Give a pointer that is only passed on the role of the callee's parameter.

    A parameter left `unknown_raw_pointer` whose other uses are all `->` field
    accesses becomes a borrow when every call it is passed to takes it as a
    borrow; a write anywhere makes it mutable. Anything else (stored, returned,
    reassigned, passed where the callee needs an array or ownership) stays
    unknown. Iterates to a fixed point so chains of calls resolve.

    Pointers passed around a cycle (recursive descent: `expr(s)` -> `term(s)`
    -> ... -> `expr(s)`) never resolve from below, so a second pass takes the
    greatest fixed point: assume every remaining unknown pointer is a borrow,
    drop each one with any other use or a non-borrow callee, and repeat. What
    survives is only field-accessed and passed to borrows or to itself, so it
    never escapes. It is mutable when it or any borrow it reaches writes.
    """
    by_name = {item.name: item for item in functions}
    changed = True
    while changed:
        changed = False
        for function in functions:
            for fact in function.pointer_facts:
                if fact.usage_kind != "unknown_raw_pointer":
                    continue
                resolved = _resolve(function, fact.variable, by_name)
                if resolved is None:
                    continue
                kind, evidence, _ = resolved
                fact.usage_kind, fact.evidence, fact.confidence = kind, evidence, 0.8
                changed = True
    facts = {
        (function.name, fact.variable): fact
        for function in functions for fact in function.pointer_facts
        if fact.usage_kind == "unknown_raw_pointer"
    }
    assumed = set(facts)
    results: dict = {}
    while True:
        results = {key: _resolve(by_name[key[0]], key[1], by_name, assumed) for key in assumed}
        failed = {key for key, value in results.items() if value is None}
        if not failed:
            break
        assumed -= failed
    mutable = {key for key in assumed if results[key][0] == "mutable_borrow"}
    while True:
        grown = {key for key in assumed - mutable if results[key][2] & mutable}
        if not grown:
            break
        mutable |= grown
    for key in assumed:
        _, evidence, _ = results[key]
        fact = facts[key]
        fact.usage_kind = "mutable_borrow" if key in mutable else "input_borrow"
        fact.evidence, fact.confidence = evidence + " (call cycle)", 0.75


def _resolve(function, name: str, by_name, assumed=frozenset()) -> tuple[str, str, set] | None:
    """(kind, evidence, assumed callee parameters it is passed to), or None."""
    parameter = next((item for item in function.parameters if item.name == name), None)
    if parameter is None or "(" in parameter.c_type:  # function pointers are never borrows
        return None
    escaped = re.escape(name)
    # `(void)name;` only silences an unused-parameter warning.
    inner = re.sub(rf"\(\s*void\s*\)\s*{escaped}\s*;", " ", _strip_literals(_body_only(function.body)))
    if not re.search(rf"\b{escaped}\b", inner):
        return "input_borrow", f"{name} is never used", set()
    sites = list(re.finditer(rf"(?<=[(,])\s*{escaped}\s*(?=[,)])", inner))
    if not sites:
        return None
    rest = re.sub(rf"\b{escaped}\s*->\s*\w+", " ", inner)
    rest = re.sub(rf"(?<=[(,])\s*{escaped}\s*(?=[,)])", " ", rest)
    if re.search(rf"\b{escaped}\b", rest):
        return None
    writes = _field_written(name, inner)
    callees, pending = [], set()
    for site in sites:
        call = _enclosing_call(inner, site.start())
        if call is None:
            return None
        callee, index = call
        if callee == function.name:
            continue
        target = by_name.get(callee)
        if target is None:
            if callee in READ_ONLY_LIBC and parameter.is_const:
                callees.append(callee)
                continue
            return None
        if index >= len(target.parameters):
            return None
        target_name = target.parameters[index].name
        kind = next(
            (item.usage_kind for item in target.pointer_facts if item.variable == target_name),
            None,
        )
        if (callee, target_name) in assumed:
            pending.add((callee, target_name))
            callees.append(callee)
        elif kind in READ_KINDS or kind == "nullable_pointer" and target.parameters[index].is_const:
            callees.append(callee)
        elif kind in WRITE_KINDS or kind == "nullable_pointer":
            writes = True
            callees.append(callee)
        else:
            return None
    if not callees:
        return None
    kind = "mutable_borrow" if writes else "input_borrow"
    return kind, f"{name} is passed as a borrow to {', '.join(sorted(set(callees)))}", pending


# Library calls that write a NUL-terminated string through their first argument
# (and only read the others), and those that only read every argument.
STRING_WRITERS = {"strcat", "strncat", "strcpy", "strncpy", "sprintf", "snprintf",
                  "memmove", "memcpy", "memset"}
STRING_READERS = {"strlen", "strcmp", "strncmp", "strspn", "strcspn", "atoi", "atol",
                  "atof", "strtol", "strtoul", "strtod", "printf", "puts", "fputs",
                  "strcasecmp", "strncasecmp", "memcmp", "isdigit", "isalpha", "isspace"}
STRING_KINDS = {"mutable_c_string", "c_string_cursor", "nullable_c_string"}
_RESOLVABLE = {"unknown_raw_pointer", "array_pointer", "output_parameter", "nullable_pointer"}


def resolve_c_strings(functions) -> None:
    """Type plain `char *` parameters that are used only as NUL-terminated
    strings: by library string calls (`strcat(s, buf)`, `strlen(s)`,
    `memmove(s + i, ...)`), by subscript, or passed whole to another project
    function that takes a string. Written ones become `mutable_c_string`
    (`&mut String`); read-only ones `c_string_cursor` (`&str`), or
    `nullable_c_string` (`Option<&str>`) when checked for NULL. A pointer that
    is stored, returned, moved, or aliased (`p = strchr(s, c)`) is left as is.
    Iterates to a fixed point so chains of string helpers resolve."""
    by_name = {item.name: item for item in functions}
    changed = True
    while changed:
        changed = False
        for function in functions:
            for fact in function.pointer_facts:
                parameter = next((p for p in function.parameters if p.name == fact.variable), None)
                if (fact.usage_kind not in _RESOLVABLE or parameter is None
                        or not _is_char_pointer(parameter.c_type) or parameter.array_length is not None):
                    continue
                use = _string_use(function, parameter.name, by_name)
                if use is None:
                    continue
                written, nullable = use
                if nullable and written:
                    continue  # shortcut: no Option<&mut String> harness slot yet
                kind = ("mutable_c_string" if written
                        else "nullable_c_string" if nullable else "c_string_cursor")
                fact.usage_kind, fact.confidence = kind, 0.8
                fact.evidence = f"{parameter.name} is only used as a NUL-terminated string"
                changed = True


def resolve_read_cursors(functions) -> None:
    """`const char **p` parameters the analyzer found used only as a cursor
    into one string (`ParameterInfo.cursor_calls`) become `string_cursor_ref`
    (`&mut &str`) when every call they are handed on to takes a cursor too;
    a cursor passed to any other function is left as is. Greatest fixed point,
    so mutually recursive parsers (`parse_value` <-> `parse_array`) resolve."""
    by_name = {item.name: item for item in functions}
    cursors = {
        (function.name, index)
        for function in functions
        for index, parameter in enumerate(function.parameters)
        if parameter.cursor_calls is not None
    }

    def forwards_ok(function, index):
        for call in function.parameters[index].cursor_calls:
            callee, _, position = call.rpartition(":")
            if callee not in by_name or not position.isdigit() or (callee, int(position)) not in cursors:
                return False
        return True

    changed = True
    while changed:
        changed = False
        for name, index in sorted(cursors):
            if not forwards_ok(by_name[name], index):
                cursors.discard((name, index))
                changed = True
    for name, index in cursors:
        function = by_name[name]
        parameter = function.parameters[index]
        fact = next((item for item in function.pointer_facts if item.variable == parameter.name), None)
        if fact is None or fact.usage_kind == "manual_free":
            continue
        fact.usage_kind, fact.confidence = "string_cursor_ref", 0.85
        fact.evidence = f"{parameter.name} is only used as a read cursor into one string"


def _string_use(function, name: str, by_name) -> tuple[bool, bool] | None:
    """(written, null-checked) when every use of `name` is a string use."""
    escaped = re.escape(name)
    inner = _strip_literals(_body_only(function.body))
    nullable = False
    null_check = rf"{escaped}\s*[!=]=\s*(?:NULL|0)\b|(?:NULL|0)\s*[!=]=\s*{escaped}\b|!\s*{escaped}\b"
    if re.search(null_check, inner):
        nullable = True
        inner = re.sub(null_check, " 0 ", inner)
        inner = re.sub(rf"\(\s*{escaped}\s*\)\s*(?=[?&|)])", " 0 ", inner)  # `if (s)`
    written, evidence = False, False
    for match in re.finditer(rf"\b{escaped}\b", inner):
        start, end = match.start(), match.end()
        after = inner[end:]
        before = inner[:start].rstrip()
        if re.match(r"\s*\[", after):
            close = _matching(inner, end + after.index("["))
            if close is None:
                return None
            written |= bool(re.match(r"\s*(?:(?:[+\-*/%&|^]|<<|>>)?=(?!=)|\+\+|--)", inner[close + 1:]))
            continue
        if before.endswith("*") and not re.search(r"[\w)\]]\s*\*$", before):
            written |= bool(re.match(r"\s*(?:(?:[+\-*/%&|^]|<<|>>)?=(?!=)|\+\+|--)", after))
            continue
        call = _enclosing_call(inner, start)
        if call is None:
            return None
        callee, index = call
        arithmetic = re.match(r"\s*\+\s*[\w\s+\-*()]*?\s*(?=[,)])", after)
        bare = re.match(r"\s*[,)]", after)
        if not (bare or arithmetic) or not re.search(r"[(,]$", before):
            return None
        if callee in STRING_WRITERS:
            written |= index == 0
            evidence = True
        elif callee in STRING_READERS:
            evidence = True
        elif callee in by_name and bare and index < len(by_name[callee].parameters):
            target = by_name[callee]
            kind = next((f.usage_kind for f in target.pointer_facts
                         if f.variable == target.parameters[index].name), None)
            if kind not in STRING_KINDS and not (
                    kind == "input_borrow" and _is_char_pointer(target.parameters[index].c_type)):
                return None
            written |= kind == "mutable_c_string"
            evidence = True
        else:
            return None
    return (written, nullable) if evidence else None


def _matching(text: str, opening: int) -> int | None:
    depth = 0
    for index in range(opening, len(text)):
        depth += {"[": 1, "]": -1}.get(text[index], 0)
        if depth == 0:
            return index
    return None


def callback_signature(c_type: str) -> tuple[str, list[str]] | None:
    """`void (*)(char, void *, unsigned long)` -> ("void", ["char", "void *", ...])."""
    match = re.fullmatch(r"\s*(.+?)\s*\(\s*\*\s*\w*\s*\)\s*\((.*)\)\s*", c_type)
    if not match or "(" in match.group(1) or "(" in match.group(2):
        return None
    params = [" ".join(item.split()) for item in match.group(2).split(",") if item.strip()]
    if params == ["void"]:
        params = []
    # Parameter names are dropped: `char character` -> `char`.
    # Drop parameter names (`char character` -> `char`, `void* buffer` -> `void*`).
    keywords = {"unsigned", "signed", "const", "struct", "enum", "long", "short", "int", "char",
                "void", "float", "double", "volatile"}
    named = []
    for item in params:
        tokens = re.findall(r"[A-Za-z_]\w*|\*", item)
        if len(tokens) > 1 and tokens[-1] != "*" and tokens[-1] not in keywords and tokens[-2] != "struct":
            item = item[: item.rfind(tokens[-1])].strip()
        named.append(item)
    params = named
    return " ".join(match.group(1).split()), params


def is_context_type(c_type: str) -> bool:
    return bool(re.fullmatch(r"\s*(?:const\s+)?void\s*\*\s*", c_type))


def _call_args(body: str, open_index: int) -> list[str] | None:
    """Top-level arguments of the call whose `(` is at `open_index`."""
    depth, current, args = 0, "", []
    for char in body[open_index + 1:]:
        if char in "([{":
            depth += 1
        elif char in ")]}":
            if depth == 0:
                if current.strip() or args:
                    args.append(current.strip())
                return args
            depth -= 1
        if char == "," and depth == 0:
            args.append(current.strip())
            current = ""
        else:
            current += char
    return None


def resolve_callbacks(functions) -> None:
    """Function-pointer parameters that are only called, and the opaque
    context pointers that are only handed to them (C's closure idiom).

    A callback parameter `out` qualifies when every use is a direct call
    (`out(...)`, `(*out)(...)`) or forwarding into a callback parameter of a
    project function, and every `void *` argument of each direct call is a
    context parameter. A context parameter (`void *buffer`, or any pointer
    passed only in a `void *` slot) qualifies when every use is such a slot
    or forwarding into a context parameter. Both sets are greatest fixed
    points, so mutually recursive formatters (`_ftoa` <-> `_etoa`) resolve.
    Safe Rust captures the context in the closure: `out: &mut dyn FnMut(..)`.
    """
    by_name = {item.name: item for item in functions}
    bodies = {item.name: _strip_literals(_body_only(item.body)) for item in functions}
    callbacks, contexts = set(), set()
    for function in functions:
        for parameter in function.parameters:
            if not parameter.is_pointer:
                continue
            if "(" in parameter.c_type:
                if callback_signature(parameter.c_type) is not None:
                    callbacks.add((function.name, parameter.name))
            else:
                contexts.add((function.name, parameter.name))

    def forwarded(body, site, kinds):
        call = _enclosing_call(body, site)
        if call is None:
            return False
        target = by_name.get(call[0])
        return (target is not None and call[1] < len(target.parameters)
                and (target.name, target.parameters[call[1]].name) in kinds)

    def callback_ok(function, name) -> bool:
        escaped = re.escape(name)
        body = re.sub(rf"\(\s*void\s*\)\s*{escaped}\s*;", " ", bodies[function.name])
        parameter = next(item for item in function.parameters if item.name == name)
        slots = callback_signature(parameter.c_type)[1]
        head = rf"(?:\b{escaped}\b|\(\s*\*\s*{escaped}\s*\))\s*(?=\()"
        for match in re.finditer(head, body):
            args = _call_args(body, match.end())
            if args is None or len(args) != len(slots):
                return False
            for arg, slot in zip(args, slots):
                if is_context_type(slot) and (function.name, arg) not in contexts:
                    return False
        rest = re.sub(head, " sm_call", body)
        for match in re.finditer(rf"\b{escaped}\b", rest):
            if not re.match(rf"{escaped}\s*[,)]", rest[match.start():]):
                return False
            if not re.search(r"[(,]\s*$", rest[:match.start()]) or not forwarded(rest, match.start(), callbacks):
                return False
        return bool(re.search(rf"\b{escaped}\b", body))

    def context_ok(function, name) -> bool:
        body = re.sub(rf"\(\s*void\s*\)\s*{re.escape(name)}\s*;", " ", bodies[function.name])
        escaped = re.escape(name)
        uses = list(re.finditer(rf"\b{escaped}\b", body))
        if not uses:
            return False
        own = {(function.name, p.name): p for p in function.parameters}
        for match in uses:
            start = match.start()
            if not re.search(r"[(,]\s*$", body[:start]) or not re.match(rf"{escaped}\s*[,)]", body[start:]):
                return False
            call = _enclosing_call(body, start)
            if call is None:
                return False
            callee, index = call
            if (function.name, callee) in callbacks:
                slots = callback_signature(own[(function.name, callee)].c_type)[1]
                if index >= len(slots) or not is_context_type(slots[index]):
                    return False
            elif not forwarded(body, start, contexts):
                return False
        return True

    while True:
        failed = {key for key in callbacks if not callback_ok(by_name[key[0]], key[1])}
        failed_ctx = {key for key in contexts if not context_ok(by_name[key[0]], key[1])}
        if not failed and not failed_ctx:
            break
        callbacks -= failed
        contexts -= failed_ctx
    for function in functions:
        for fact in function.pointer_facts:
            key = (function.name, fact.variable)
            if key in callbacks:
                fact.usage_kind, fact.confidence = "callback", 0.85
                fact.evidence = f"{fact.variable} is a function pointer that is only called or forwarded"
            elif key in contexts:
                fact.usage_kind, fact.confidence = "callback_context", 0.85
                fact.evidence = f"{fact.variable} is only passed as a callback's context"


def _strip_literals(source: str) -> str:
    source = re.sub(r"/\*.*?\*/", " ", source, flags=re.DOTALL)
    source = re.sub(r"//[^\n]*", " ", source)
    source = re.sub(r"'(?:\\.|[^'\\])'", "0", source)
    return re.sub(r'"(?:\\.|[^"\\])*"', '""', source)


def _enclosing_call(body: str, position: int) -> tuple[str, int] | None:
    """Name of the call whose argument list contains `position`, and the index."""
    depth, commas = 0, 0
    for index in range(position - 1, -1, -1):
        char = body[index]
        if char in ")]":
            depth += 1
        elif char in "([":
            if depth:
                depth -= 1
                continue
            if char == "[":
                return None
            match = re.search(r"([A-Za-z_]\w*)\s*$", body[:index])
            if not match or match.group(1) in {"if", "while", "for", "switch", "return", "sizeof"}:
                return None
            return match.group(1), commas
        elif char == "," and depth == 0:
            commas += 1
        elif char in ";{}" and depth == 0:
            return None
    return None


def _is_char_pointer(c_type: str) -> bool:
    """Plain `char` only: `unsigned char`/`uint8_t` buffers are bytes, not text."""
    base = re.sub(r"\b(?:const|restrict|__restrict|volatile)\b", " ", c_type)
    return c_type.count("*") == 1 and " ".join(base.replace("*", " ").split()) == "char"


def pointer_to_array_dims(c_type: str) -> tuple[str, list[int]] | None:
    """`unsigned char (*)[4][4]` -> ("unsigned char", [4, 4])."""
    match = re.fullmatch(r"\s*(.+?)\s*\(\s*\*\s*\)\s*((?:\[\s*\d+\s*\])+)\s*", c_type)
    if not match:
        return None
    element = " ".join(re.sub(r"\b(?:const|volatile)\b", " ", match.group(1)).split())
    return element, [int(item) for item in re.findall(r"\d+", match.group(2))]


def _pointer_escapes(name: str, body: str) -> bool:
    """The pointer itself (not a character it reads) leaves the function."""
    inner = _strip_literals(_body_only(body))
    escaped = re.escape(name)
    return bool(
        # return s; / return s + 1;  (but not return s[0]; or return *s;)
        re.search(rf"\breturn\s+\(?\s*{escaped}\s*(?:[+\-;)])", inner)
        # stored into a field, through an output pointer, or into an array slot
        or re.search(rf"(?:->\s*\w+|\.\s*\w+|\]|\*\s*\w+)\s*=\s*\(?\s*{escaped}\s*[;+\-)]", inner)
    )
