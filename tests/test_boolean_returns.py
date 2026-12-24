import pytest

from safemap.analysis.idiom_detector import _is_truth_value


@pytest.mark.parametrize("expression", [
    "a == b", "strlen(s) <= MAX", "(x.a == y.a) && (x.b == y.b)", "p->n > 0", "0", "(1)",
    "!p", "!find(p, 1 + 2)", "a > b ? 1 : 0", "isalpha(c)", "c == '?' || c == ')'", "a + b < c",
])
def test_truth_values(expression):
    assert _is_truth_value(expression)


@pytest.mark.parametrize("expression", [
    # parson json_value_get_boolean and sds sdscmp: -1 is not "true".
    "json_value_get_type(value) == JSONBoolean ? value->value.boolean : -1",
    "l1>l2? 1: (l1<l2? -1: 0)",
    "a - b + (c > d)", "f(a > b)", "p->next", "x << 2", "flags & (a == b)", "n", "-1", "(a > b) + (c > d)",
])
def test_other_integers(expression):
    assert not _is_truth_value(expression)
