import sys
from pathlib import Path

from safemap.validation.clippy_runner import function_spans

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from harness_mutation_check import mutants, public_functions  # noqa: E402

SOURCE = """const T: [u8; 2] = [1, 2];
pub fn set(iv: &[u8; 16], n: usize) -> [u8; 2] {
    T
}
trait Tr { fn later(&self, x: [u8; 4]); }
fn helper() -> u8 { 1 }
"""


def test_array_types_in_a_signature_do_not_hide_the_function() -> None:
    assert function_spans(SOURCE) == [("set", 2, 4), ("helper", 6, 6)]
    assert list(public_functions(SOURCE)) == ["set"]


def test_comments_are_not_mutated() -> None:
    found = mutants("fn f(a: i32) -> i32 {\n    // C: a - 1\n    a + 2 // a - 3\n}", 9)
    assert [label.split("@")[0] for label, _ in found if label.startswith("arithmetic")] == ["arithmetic:+->-"]
    assert all("// C: a - 1" in code and "// a - 3" in code for _, code in found)
