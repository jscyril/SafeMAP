import pytest

from safemap.translation.signature_generator import call_interface, rust_identifier


@pytest.mark.parametrize("planned, written", [
    ("pub fn f(a: u64, b: Box<t>) -> i32", "pub fn f(mut a: u64, mut b: Box<t>) -> i32"),
    ("pub fn f(c: i8) -> bool", "pub fn f(_c: i8) -> bool"),
    ("pub fn f(a: u64, b: u64) -> u64", "pub fn f(\n    a: u64,\n    b: u64,\n) -> u64 "),
    ("pub fn f(o: Option<&t>, n: &str) -> Option<&v>", "pub fn f<'a>(o: Option<&'a t>, n: &str) -> Option<&'a v>"),
    ("pub fn f(n: Box<t>) -> ()", "pub fn f(n: Box<t>)"),
    ("pub fn f(out: &mut dyn FnMut(i8, u64)) -> u64", "pub fn f(mut out: &mut dyn FnMut(i8, u64)) -> u64"),
])
def test_same_call_interface(planned: str, written: str) -> None:
    assert call_interface(planned) == call_interface(written)


@pytest.mark.parametrize("written", [
    "pub fn f(a: &i32) -> i32", "pub fn f(a: &mut i32) -> i64", "pub fn g(a: &mut i32) -> i32",
    "pub fn f(a: &mut i32, b: i32) -> i32", "pub fn f(a: std::string::String) -> i32", "fn f(a: &mut i32) -> i32",
])
def test_different_call_interface(written: str) -> None:
    assert call_interface("pub fn f(a: &mut i32) -> i32") != call_interface(written)


def test_self_is_not_a_raw_identifier() -> None:
    assert (rust_identifier("self"), rust_identifier("type")) == ("self_", "r#type")
