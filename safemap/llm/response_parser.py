from __future__ import annotations

import re


def parse_function_response(response: str, expected_name: str) -> str:
    text = response.strip()
    fenced = re.fullmatch(r"```(?:rust)?\s*(.*?)\s*```", text, re.DOTALL)
    if fenced:
        text = fenced.group(1).strip()
    match = re.search(
        rf"(?:pub(?:\([^)]*\))?\s+)?(?:unsafe\s+)?fn\s+{re.escape(expected_name)}\s*"
        r"(?:<[^>{}]*>)?\s*\(",
        text,
    )
    if not match:
        raise ValueError(f"Response does not contain function {expected_name}")
    start = match.start()
    opening = text.find("{", match.end())
    if opening < 0:
        raise ValueError("Function response has no body")
    closing = matching_brace(text, opening)
    if closing is None:
        raise ValueError("Function response has unbalanced braces")
    before = text[:start].strip()
    after = text[closing + 1:].strip()
    if before or after:
        raise ValueError("Response must contain exactly one function and no prose")
    function = text[start:closing + 1]
    reject_forbidden_constructs(function)
    return function


_ITEM = re.compile(r"(pub(?:\([^)]*\))?\s+)?fn\s+(?:r#)?(\w+)")
_SKIP = re.compile(r"\s+|//[^\n]*|/\*.*?\*/|#\[[^\]]*\]", re.DOTALL)


def top_level_functions(text: str) -> list[tuple[str, bool, int, int]] | None:
    """(name, is_pub, start, end) of each top-level `fn`; None if anything other
    than functions, comments and attributes is at the top level."""
    items = []
    position = 0
    while True:
        while (skip := _SKIP.match(text, position)) and skip.end() > position:
            position = skip.end()
        if position >= len(text):
            return items
        match = _ITEM.match(text, position)
        if match is None:
            return None
        opening = text.find("{", match.end())
        closing = matching_brace(text, opening) if opening >= 0 else None
        if closing is None:
            return None
        items.append((match.group(2), bool(match.group(1)), position, closing + 1))
        position = closing + 1


def parse_unit_response(response: str, public: list[str], private: list[str]) -> str:
    """Several top-level functions: exactly `public` (as `pub fn`) and
    `private` (as plain `fn`), with only comments and attributes between them."""
    text = response.strip()
    fenced = re.fullmatch(r"```(?:rust)?\s*(.*?)\s*```", text, re.DOTALL)
    if fenced:
        text = fenced.group(1).strip()
    found = top_level_functions(text)
    if found is None:
        raise ValueError("Response must contain only the functions " + ", ".join(public + private))
    items = {name: is_pub for name, is_pub, _, _ in found}
    missing = [name for name in public + private if name not in items]
    if missing:
        raise ValueError("Response does not define " + ", ".join(missing))
    extra = sorted(set(items) - set(public) - set(private))
    if extra:
        raise ValueError("Response defines functions that were not asked for: " + ", ".join(extra))
    for name in public:
        if not items[name]:
            raise ValueError(f"{name} must be public (`pub fn`)")
    for name in private:
        if items[name]:
            raise ValueError(f"{name} must be private (`fn`, not `pub fn`)")
    reject_forbidden_constructs(text)
    return text


_LITERAL_OR_COMMENT = re.compile(
    r"""//[^\n]*|/\*.*?\*/|'(?:"|\\")'|\br(\#*)".*?"\1|"(?:\\.|[^"\\])*\"""", re.DOTALL,
)


def reject_forbidden_constructs(source: str) -> None:
    # A comment or message may mention `unsafe`; `extern "C"` keeps its string.
    source = _LITERAL_OR_COMMENT.sub(lambda m: '"C"' if m[0] == '"C"' else " ", source)
    checks = {
        "unsafe Rust": r"\bunsafe\b",
        "extern C": r"\bextern\s+\"C\"",
        "raw pointer type": r"\*(?:const|mut)\s+",
        "placeholder code": r"\b(?:todo|unimplemented)!\s*\(",
    }
    for label, pattern in checks.items():
        if re.search(pattern, source):
            raise ValueError(f"Response introduces forbidden {label}")


def matching_brace(source: str, opening: int) -> int | None:
    depth = 0
    state = "code"
    index = opening
    while index < len(source):
        char = source[index]
        pair = source[index:index + 2]
        if state == "code":
            if pair == "//":
                state = "line_comment"
                index += 1
            elif pair == "/*":
                state = "block_comment"
                index += 1
            elif char == '"':
                state = "string"
            elif char == "'":
                state = "char"
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    return index
        elif state == "line_comment" and char == "\n":
            state = "code"
        elif state == "block_comment" and pair == "*/":
            state = "code"
            index += 1
        elif state in {"string", "char"}:
            if char == "\\":
                index += 1
            elif (state == "string" and char == '"') or (state == "char" and char == "'"):
                state = "code"
        index += 1
    return None
