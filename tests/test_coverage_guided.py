"""Input generators used only by the coverage-guided stage."""
import random
from safemap.validation.coverage_guided import _mutate_bytes, _mutate_scalar, _mutate_text, _text_pieces


def test_byte_buffers_reach_nul_and_non_ascii_bytes() -> None:
    rng = random.Random(1)
    seen = set()
    for _ in range(300):
        seen |= set(_mutate_bytes(list(b"abc"), rng, ["x"], []))
    assert 0 in seen and any(b >= 0x80 for b in seen)


def test_macro_characters_and_mined_lengths_reach_strings() -> None:
    constants = [59, 60, 61, 254, 255, 256]
    assert "<" in _text_pieces('int f(const char *op) { return op[0] == 1; }', constants)
    rng = random.Random(2)
    lengths = {len(_mutate_text("ab", rng, ["x"], constants)) for _ in range(400)}
    assert 255 in lengths


def test_integers_reach_powers_of_two() -> None:
    rng = random.Random(3)
    values = {_mutate_scalar(3, "u64", rng, []) for _ in range(2000)}
    assert {256, 65536} & values


def test_enum_constants_are_mined(tmp_path) -> None:
    from safemap.validation.coverage_guided import _enum_constants, _enum_table
    source = tmp_path / "s.c"
    source.write_text("enum { SYMBOL_LT = 0x3c, SYMBOL_TF = 0x7e };\n"
                      "static const size_t MAX_SIZE = sizeof(char) * 255;\n")
    table = _enum_table(source)
    assert 0x3c in _enum_constants("int f(char c) { return c == SYMBOL_LT; }", table)
    assert 255 in _enum_constants("int g(const char *s) { return strlen(s) <= MAX_SIZE; }", table)


def test_llm_input_replies_are_parsed_and_typed() -> None:
    from types import SimpleNamespace
    from safemap.validation.llm_inputs import _slot_value, _BAD, parse

    assert parse('Sure:\n```json\n[{"s": "a"}]\n```') == [{"s": "a"}]
    assert parse("no json here") == [] and parse('{"s": 1}') == []
    text = SimpleNamespace(kind="str", nullable=False, rust="")
    assert _slot_value(text, "ok", None) == "ok"
    assert _slot_value(text, "a\0b", None) is _BAD and _slot_value(text, None, None) is _BAD
    byte = SimpleNamespace(kind="scalar", rust="u8", nullable=True)
    assert _slot_value(byte, "#", None) == 35 and _slot_value(byte, 256, None) is _BAD
    assert _slot_value(byte, True, None) is _BAD and _slot_value(byte, None, None) is None
    buf = SimpleNamespace(kind="slice", rust="i8", nullable=False, mutable=False, length=None)
    assert _slot_value(buf, "é", None) == [-61, -87]
    arr = SimpleNamespace(kind="array", rust="i32", nullable=False, mutable=False, length=2)
    assert _slot_value(arr, [1, 2], None) == [1, 2] and _slot_value(arr, [1], None) is _BAD
