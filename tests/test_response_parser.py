import pytest

from safemap.llm.response_parser import parse_function_response
from safemap.llm.response_parser import reject_forbidden_constructs


def test_accepts_single_fenced_function() -> None:
    result = parse_function_response(
        "```rust\npub fn sum(values: &[i32]) -> i32 { values.iter().sum() }\n```",
        "sum",
    )
    assert result.startswith("pub fn sum")


def test_rejects_prose() -> None:
    with pytest.raises(ValueError, match="exactly one function"):
        parse_function_response("Here it is:\nfn f() {}", "f")


def test_rejects_forbidden_constructs_in_direct_source() -> None:
    with pytest.raises(ValueError, match="placeholder code"):
        reject_forbidden_constructs("pub fn f() { todo!() }")


@pytest.mark.parametrize("source", [
    "// no unsafe/libc available\nfn f() {}",
    "/* unsafe { } */ fn f() {}",
    'fn f() { println!("unsafe {}", 1); }',
    'fn f() { g(r#"a " unsafe"#); }',
])
def test_comments_and_strings_may_mention_forbidden_constructs(source: str) -> None:
    reject_forbidden_constructs(source)


@pytest.mark.parametrize("source", [
    "fn f() { unsafe { g() } }",
    'fn f() { let u = "http://x"; unsafe { g() } }',
    "fn f<'a>(x: &'a u8) { let q = '\"'; unsafe { g() } let r = '\"'; }",
    "// note\nfn f() { unsafe { g() } }",
    'extern "C" { fn g(); }',
    "fn f(p: *const u8) {}",
])
def test_forbidden_constructs_are_found_beside_comments_and_strings(source: str) -> None:
    with pytest.raises(ValueError, match="forbidden"):
        reject_forbidden_constructs(source)
