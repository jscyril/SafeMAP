from pathlib import Path

from safemap.analysis.c_analyzer import analyze_c_project
from safemap.analysis.dependency_graph import create_translation_units
from safemap.artifacts import ArtifactStore
from safemap.ingestion.project_loader import ingest_project
from safemap.llm.client import StaticLLMClient
from safemap.models import FunctionInfo, ParameterInfo, PointerFact, StructInfo
from safemap.translation.migration_planner import create_migration_plans
from safemap.translation.safe_synthesizer import detect_synthesis_rule
from safemap.translation.signature_generator import plan_signature, projection_issue
from safemap.translation.unit_synthesis import synthesize_units
from safemap.validation.unit_harness import validate_units

C_SOURCE = """
#include <stddef.h>
struct counter { int count; int step; int *label; };

int clamp_add(int a, int b) {
    int total = a + b;
    if (total > 50) return 50;
    return total;
}

int counter_next(struct counter *c) {
    if (!c) return -1;
    c->count += c->step;
    return c->count;
}

int uses_label(struct counter *c) {
    return c->label != NULL;
}
"""

CORRECT_CLAMP = """pub fn clamp_add(a: i32, b: i32) -> i32 {
    let total = a + b;
    if total > 50 { 50 } else { total }
}"""

# Boundary off-by-one (51 instead of 50): needs constant-mined inputs.
WRONG_CLAMP = """pub fn clamp_add(a: i32, b: i32) -> i32 {
    let total = a + b;
    if total > 51 { 50 } else { total }
}"""

COUNTER_NEXT = """pub fn counter_next(c: Option<&mut counter>) -> Result<i32, i32> {
    match c {
        None => Err(-1),
        Some(c) => { c.count += c.step; Ok(c.count) }
    }
}"""


def _plan(tmp_path: Path, source: str = C_SOURCE):
    project_dir = tmp_path / "proj"
    project_dir.mkdir(parents=True)
    (project_dir / "lib.c").write_text(source, encoding="utf-8")
    store = ArtifactStore.create(tmp_path / "out", "proj")
    project = ingest_project(project_dir, store)
    analysis = analyze_c_project(project)
    units = create_translation_units(analysis)
    plans = create_migration_plans(analysis, units)
    return project, analysis, units, plans, store


def _run(tmp_path: Path, responses: dict[str, str], source: str = C_SOURCE):
    project, analysis, units, plans, store = _plan(tmp_path, source)
    crate = store.path("final/rust")
    outcomes = synthesize_units(
        analysis, units, plans, crate, store,
        project_name="proj", source_files=project.c_files,
        client=StaticLLMClient(responses), max_repair_attempts=0,
    )
    compiled = [item.unit_id for item in outcomes if item.status == "compiled"]
    behavior = validate_units(
        Path(project.c_files[0]), crate, store.path("validation/units"),
        analysis.functions, plans, analysis.structs, compiled, cases=200, seed=3,
    )
    by_function = {item.function: item for item in outcomes}
    return by_function, {item.function: item for item in behavior.values()}, plans


def test_correct_translation_is_accepted_and_wrong_one_rejected(tmp_path: Path) -> None:
    good, good_behavior, _ = _run(tmp_path / "good", {
        "int clamp_add": CORRECT_CLAMP, "int counter_next": COUNTER_NEXT,
    })
    assert good["clamp_add"].status == "compiled"
    assert good_behavior["clamp_add"].status == "passed"
    # Scalar-field projection: the pointer field `label` is never touched.
    assert good_behavior["counter_next"].status == "passed"

    bad, bad_behavior, _ = _run(tmp_path / "bad", {
        "int clamp_add": WRONG_CLAMP, "int counter_next": COUNTER_NEXT,
    })
    assert bad["clamp_add"].status == "compiled"
    assert bad_behavior["clamp_add"].status == "failed"
    assert bad_behavior["clamp_add"].first_mismatch is not None
    # One unit's behavioral failure does not affect the other unit.
    assert bad_behavior["counter_next"].status == "passed"


def test_out_of_bounds_c_read_is_undefined_and_main_is_the_original(tmp_path: Path) -> None:
    source = """
int first(const int *arr, int len) { return arr[0] + len - len; }
int main(void) { return 7; }
"""
    outcomes, behavior, plans = _run(tmp_path, {
        "int first": "pub fn first(arr: &[i32]) -> i32 { arr[0] }",
        "int main": "pub fn main() -> i32 { 7 }",
    }, source)
    assert {plan.function: plan.target_signature for plan in plans}["first"] == "pub fn first(arr: &[i32]) -> i32"
    # Reading arr[0] of an empty slice is UB in C: excluded, not a mismatch.
    assert behavior["first"].status == "passed", behavior["first"].reason
    assert behavior["first"].undefined_cases > 0
    assert behavior["main"].status == "passed", behavior["main"].reason


def test_harness_stays_aligned_when_a_rust_unit_is_dropped(tmp_path: Path) -> None:
    # pair_total's Rust interface does not build in the harness; the units after
    # it must still be compared with their own C outputs, not a neighbour's.
    source = """
struct Pair { int left; int right; };
int pair_total(const struct Pair *pair) { return pair->left + pair->right; }
int square(int value) { return value * value; }
"""
    project, analysis, units, plans, store = _plan(tmp_path, source)
    crate = store.path("final/rust")
    synthesize_units(
        analysis, units, plans, crate, store, project_name="proj", source_files=project.c_files,
        client=StaticLLMClient({
            "int pair_total": "pub fn pair_total(pair: &Pair) -> i32 { pair.left + pair.right }",
            "int square": "pub fn square(value: i32) -> i32 { value * value }",
        }), max_repair_attempts=0,
    )
    lib = crate / "src" / "lib.rs"
    # Simulate a translation whose interface the harness cannot call.
    lib.write_text(lib.read_text().replace("pub fn pair_total(pair: &Pair)", "pub fn pair_total(pair: &mut Pair)"))
    ids = [plan.unit_id for plan in plans if plan.status == "planned"]
    behavior = {item.function: item for item in validate_units(
        Path(project.c_files[0]), crate, store.path("validation/units"),
        analysis.functions, plans, analysis.structs, ids, cases=100, seed=3,
    ).values()}
    assert behavior["pair_total"].status == "harness_build_failed"
    assert behavior["square"].status == "passed", behavior["square"].reason


def test_signature_mismatch_and_unsafe_are_not_admitted(tmp_path: Path) -> None:
    outcomes, _, _ = _run(tmp_path, {
        "int clamp_add": "pub fn clamp_add(a: i64, b: i64) -> i64 { a + b }",
        "int counter_next": "pub fn counter_next(c: Option<&mut counter>) -> Result<i32, i32> { unsafe { Ok(0) } }",
    })
    assert outcomes["clamp_add"].status == "compile_failed"
    assert "Signature mismatch" in outcomes["clamp_add"].reason
    assert outcomes["counter_next"].status == "rejected_policy"


def test_pointer_field_access_blocks_projection(tmp_path: Path) -> None:
    _, _, _, plans, _ = _plan(tmp_path)
    by_function = {plan.function: plan for plan in plans}
    assert by_function["counter_next"].status == "planned"
    assert by_function["counter_next"].target_signature == (
        "pub fn counter_next(c: Option<&mut counter>) -> Result<i32, i32>"
    )
    assert by_function["uses_label"].status == "rejected"
    assert any("non-scalar field `label`" in item for item in by_function["uses_label"].signature_issues)


def test_projection_follows_bare_arguments_into_callees() -> None:
    struct = StructInfo("s", [{"name": "x", "type": "int"}, {"name": "p", "type": "int *"}], "a.c", 1)
    reader = FunctionInfo("read_x", "int", [ParameterInfo("v", "struct s *", True)],
                          "int read_x(struct s *v) { return v->x; }", "a.c", 1, 1)
    leaker = FunctionInfo("read_p", "int", [ParameterInfo("v", "struct s *", True)],
                          "int read_p(struct s *v) { return v->p[0]; }", "a.c", 1, 1)
    caller = FunctionInfo("outer", "int", [ParameterInfo("w", "struct s *", True)],
                          "int outer(struct s *w) { assert(w && \"x\"); if (w) return read_x(w); return 0; }",
                          "a.c", 1, 1)
    bad_caller = FunctionInfo("outer2", "int", [ParameterInfo("w", "struct s *", True)],
                              "int outer2(struct s *w) { return read_p(w); }", "a.c", 1, 1)
    functions = {item.name: item for item in (reader, leaker, caller, bad_caller)}
    assert projection_issue(caller, "w", struct, functions) is None
    assert "read_p" in projection_issue(bad_caller, "w", struct, functions)


def test_ternary_null_test_is_not_an_escape() -> None:
    struct = StructInfo("s", [{"name": "n", "type": "int"}, {"name": "p", "type": "int *"}], "a.c", 1)
    getter = FunctionInfo("count", "int", [ParameterInfo("v", "const struct s *", True, True)],
                          "int count(const struct s *v) { return v ? v->n : 0; }", "a.c", 1, 1)
    keeper = FunctionInfo("keep", "int", [ParameterInfo("v", "struct s *", True)],
                          "int keep(struct s *v) { saved = v ? v : 0; return 0; }", "a.c", 1, 1)
    assert projection_issue(getter, "v", struct) is None
    assert "escapes" in projection_issue(keeper, "v", struct)


def test_planner_rejects_types_it_cannot_map() -> None:
    function = FunctionInfo(
        "copy", "void *",
        [ParameterInfo("dst", "void *", True), ParameterInfo("fp", "FILE *", True)],
        "void *copy(void *dst, FILE *fp) { return dst; }", "a.c", 1, 1,
        pointer_facts=[PointerFact("dst", "void *", "nullable_pointer", "", 0.9)],
    )
    _, issues = plan_signature(function, structs=[])
    assert any("opaque pointee `void`" in item for item in issues)
    assert any("FILE" in item for item in issues)
    assert any(item.startswith("return:") for item in issues)


def test_nullable_rule_requires_exact_shape() -> None:
    function = FunctionInfo(
        "first_or", "int", [ParameterInfo("p", "const int *", True, True)],
        "int first_or(const int *p) { if (p == NULL) return 0; int x = p[1]; return x * 2; }",
        "a.c", 1, 1,
        pointer_facts=[PointerFact("p", "const int *", "nullable_pointer", "", 0.9)],
    )
    from safemap.models import MigrationPlan
    plan = MigrationPlan("unit_0", "pub fn first_or(p: Option<&i32>) -> i32", [], [], [])
    # The old rule emitted `Some(v) => *v` for any nullable-pointer function.
    assert detect_synthesis_rule(function, plan) is None


def test_provider_outage_aborts_instead_of_scoring_failure(tmp_path: Path) -> None:
    import pytest
    from safemap.llm.client import LLMClient, ProviderUnavailable

    class Down(LLMClient):
        def generate(self, prompt, system_prompt=None):
            raise ProviderUnavailable("HTTP 503")

    project, analysis, units, plans, store = _plan(tmp_path)
    with pytest.raises(ProviderUnavailable):
        synthesize_units(
            analysis, units, plans, store.path("final/rust"), store,
            project_name="proj", source_files=project.c_files, client=Down(),
        )


STRING_FIELD_SOURCE = """
#include <stddef.h>
struct rec { int id; char *name; };

int name_score(const struct rec *r) {
    if (r->name == NULL) return -r->id;
    if (r->name[0] == 'a') return r->id + 1;
    return r->id;
}
"""

NAME_SCORE = """pub fn name_score(r: &rec) -> i32 {
    match r.name.as_deref() {
        None => -r.id,
        Some(name) if name.starts_with('a') => r.id + 1,
        Some(_) => r.id,
    }
}"""

# Ignores the NULL case: must be caught by the differential test.
WRONG_NAME_SCORE = """pub fn name_score(r: &rec) -> i32 {
    match r.name.as_deref() {
        Some(name) if name.starts_with('a') => r.id + 1,
        _ => r.id,
    }
}"""


def test_string_field_struct_is_planned_and_validated(tmp_path: Path) -> None:
    _, _, _, plans, _ = _plan(tmp_path / "plan", STRING_FIELD_SOURCE)
    plan = {item.function: item for item in plans}["name_score"]
    assert plan.status == "planned", plan.reason
    assert plan.target_signature == "pub fn name_score(r: &rec) -> i32"

    _, good, _ = _run(tmp_path / "good", {"int name_score": NAME_SCORE}, STRING_FIELD_SOURCE)
    assert good["name_score"].status == "passed", good["name_score"].reason
    _, bad, _ = _run(tmp_path / "bad", {"int name_score": WRONG_NAME_SCORE}, STRING_FIELD_SOURCE)
    assert bad["name_score"].status == "failed"


ARRAY_FIELD_SOURCE = """
struct key { unsigned char bytes[24]; int offsets[3]; };

int mix(struct key *k, int n) {
    k->bytes[n & 7] ^= 1;
    return k->bytes[23] - k->bytes[0] + (k->offsets[2] & 255);
}
"""

MIX = """pub fn mix(k: &mut key, n: i32) -> i32 {
    k.bytes[(n & 7) as usize] ^= 1;
    k.bytes[23] as i32 - k.bytes[0] as i32 + (k.offsets[2] & 255)
}"""


def test_array_fields_are_one_table_per_case_and_validated(tmp_path: Path) -> None:
    """One statement per element made tiny-AES-c's harness need over 8 GB to compile."""
    _, good, _ = _run(tmp_path / "good", {"int mix": MIX}, ARRAY_FIELD_SOURCE)
    assert good["mix"].status == "passed", good["mix"].reason
    _, bad, _ = _run(tmp_path / "bad", {"int mix": MIX.replace("bytes[23]", "bytes[22]")}, ARRAY_FIELD_SOURCE)
    assert bad["mix"].status == "failed"
    harnesses = list((tmp_path / "good").rglob("c_harness.c"))
    assert harnesses and all(".bytes[1] =" not in path.read_text() for path in harnesses)


CURSOR_SOURCE = """
int count_digits(const char *s) {
    int n = 0;
    while (*s) {
        if (*s >= '0' && *s <= '9') n++;
        s++;
    }
    return n;
}
"""

COUNT_DIGITS = """pub fn count_digits(s: &str) -> i32 {
    s.bytes().take_while(|b| *b != 0).filter(|b| b.is_ascii_digit()).count() as i32
}"""

# Off by one on '9': caught by differential testing.
WRONG_COUNT_DIGITS = """pub fn count_digits(s: &str) -> i32 {
    s.bytes().filter(|b| (b'0'..b'9').contains(b)).count() as i32
}"""


def test_scanned_string_is_planned_as_str_and_validated(tmp_path: Path) -> None:
    _, _, _, plans, _ = _plan(tmp_path / "plan", CURSOR_SOURCE)
    plan = {item.function: item for item in plans}["count_digits"]
    assert plan.status == "planned", plan.reason
    assert plan.target_signature == "pub fn count_digits(s: &str) -> i32"
    _, good, _ = _run(tmp_path / "good", {"int count_digits": COUNT_DIGITS}, CURSOR_SOURCE)
    assert good["count_digits"].status == "passed", good["count_digits"].reason
    _, bad, _ = _run(tmp_path / "bad", {"int count_digits": WRONG_COUNT_DIGITS}, CURSOR_SOURCE)
    assert bad["count_digits"].status == "failed"


GRID_SOURCE = """
#include <stdint.h>
typedef uint8_t state_t[4][4];

static void transpose_add(state_t *state, uint8_t k) {
    uint8_t i, j, t;
    for (i = 0; i < 4; ++i) {
        for (j = i + 1; j < 4; ++j) {
            t = (*state)[i][j];
            (*state)[i][j] = (*state)[j][i];
            (*state)[j][i] = t;
        }
    }
    for (i = 0; i < 4; ++i) (*state)[i][i] ^= k;
}
"""

TRANSPOSE_ADD = """pub fn transpose_add(state: &mut [[u8; 4]; 4], k: u8) -> () {
    for i in 0..4 {
        for j in (i + 1)..4 {
            let t = state[i][j];
            state[i][j] = state[j][i];
            state[j][i] = t;
        }
    }
    for i in 0..4 { state[i][i] ^= k; }
}"""

# Forgets the diagonal update: the printed state differs.
WRONG_TRANSPOSE_ADD = """pub fn transpose_add(state: &mut [[u8; 4]; 4], k: u8) -> () {
    for i in 0..4 {
        for j in (i + 1)..4 {
            let t = state[i][j];
            state[i][j] = state[j][i];
            state[j][i] = t;
        }
    }
}"""


def test_pointer_to_array_is_planned_and_validated(tmp_path: Path) -> None:
    _, _, _, plans, _ = _plan(tmp_path / "plan", GRID_SOURCE)
    plan = {item.function: item for item in plans}["transpose_add"]
    assert plan.status == "planned", plan.reason
    assert plan.target_signature == "pub fn transpose_add(state: &mut [[u8; 4]; 4], k: u8) -> ()"
    _, good, _ = _run(tmp_path / "good", {"void transpose_add": TRANSPOSE_ADD}, GRID_SOURCE)
    assert good["transpose_add"].status == "passed", good["transpose_add"].reason
    _, bad, _ = _run(tmp_path / "bad", {"void transpose_add": WRONG_TRANSPOSE_ADD}, GRID_SOURCE)
    assert bad["transpose_add"].status == "failed"


def test_mined_constants_parse_c_literals() -> None:
    from safemap.validation.unit_harness import _mined_constants
    values = _mined_constants('a = 010; b = 0x10; c = 3; s = "0123456789"; d = 089;')
    assert {8, 16, 3} <= set(values)
    assert 123456789 not in values and 89 not in values


HOOK_SOURCE = """
void _putchar(char character);
static int is_digit(char ch) { return (ch >= '0') && (ch <= '9'); }
static int emit(int x) { _putchar('a'); return x; }
"""


def test_missing_program_hook_does_not_block_other_units(tmp_path: Path) -> None:
    _, behavior, _ = _run(tmp_path, {
        "int is_digit": "pub fn is_digit(ch: i8) -> bool { (b'0' as i8..=b'9' as i8).contains(&ch) }",
        "int emit": "pub fn emit(x: i32) -> i32 { x }",
    }, HOOK_SOURCE)
    assert behavior["is_digit"].status == "passed", behavior["is_digit"].reason
    # Every call reaches the missing hook: no defined C behavior to compare.
    assert behavior["emit"].status == "insufficient_defined_inputs"


KEYWORD_SOURCE = """
#include <string.h>
int keyword(const char *s) {
    if (strcmp(s, "begin") == 0) return 1;
    if (s[0] == '#') return 2;
    return 0;
}
"""

# Wrong only on the exact keyword "begin", which random strings never produce.
WRONG_KEYWORD = """pub fn keyword(s: &str) -> i32 {
    if s == "begin" { 3 } else if s.starts_with('#') { 2 } else { 0 }
}"""


def test_coverage_guided_inputs_reach_a_keyword_branch(tmp_path: Path) -> None:
    project, analysis, units, plans, store = _plan(tmp_path, KEYWORD_SOURCE)
    crate = store.path("final/rust")
    outcomes = synthesize_units(
        analysis, units, plans, crate, store, project_name="proj", source_files=project.c_files,
        client=StaticLLMClient({"int keyword": WRONG_KEYWORD}), max_repair_attempts=0,
    )
    compiled = [item.unit_id for item in outcomes if item.status == "compiled"]
    assert compiled

    def run(guided: bool):
        return next(iter(validate_units(
            Path(project.c_files[0]), crate, store.path(f"validation/{guided}"),
            analysis.functions, plans, analysis.structs, compiled, cases=200, seed=3, guided=guided,
        ).values()))

    assert run(False).status == "passed"  # the input gap this closes
    guided = run(True)
    assert guided.status == "failed", guided.reason
    assert guided.guided_cases > 0
    assert guided.random_edges_covered < guided.edges_covered <= guided.edges


def test_behavior_retry_sends_a_counterexample_and_keeps_the_fix(tmp_path: Path) -> None:
    source = """
int clamp_add(int a, int b) {
    int total = a + b;
    if (total > 50) return 50;
    return total;
}
"""
    project, analysis, units, plans, store = _plan(tmp_path, source)
    crate = store.path("final/rust")
    client = StaticLLMClient([WRONG_CLAMP, CORRECT_CLAMP])

    def check(plan):
        return validate_units(
            Path(project.c_files[0]), crate, store.path(f"validation/feedback/{plan.unit_id}"),
            analysis.functions, [plan], analysis.structs, [plan.unit_id], cases=200, seed=11,
        ).get(plan.unit_id)

    outcomes = synthesize_units(
        analysis, units, plans, crate, store, project_name="proj", source_files=project.c_files,
        client=client, max_repair_attempts=0, behavior_check=check, max_behavior_retries=2,
    )
    outcome = next(item for item in outcomes if item.function == "clamp_add")
    assert outcome.status == "compiled"
    assert outcome.behavior_retries == 1 and outcome.llm_calls == 2
    assert outcome.rust_code == CORRECT_CLAMP
    prompt = (store.path("prompts") / f"{outcome.unit_id}_behavior_1.txt").read_text()
    assert "behaves differently" in prompt and "C output" in prompt


CALLBACK_SOURCE = """
#include <stddef.h>
typedef void (*out_fn)(char c, void *ctx, size_t idx);
size_t emit_rev(out_fn out, void *ctx, size_t idx, const char *buf, size_t len) {
    while (len) { out(buf[--len], ctx, idx++); }
    return idx;
}
"""

EMIT_REV = """pub fn emit_rev(out: &mut dyn FnMut(i8, u64), idx: u64, buf: &[u8]) -> u64 {
    let mut idx = idx;
    for &b in buf.iter().rev() { out(b as i8, idx); idx += 1; }
    idx
}"""


def test_callback_parameter_becomes_a_closure_and_calls_are_compared(tmp_path: Path) -> None:
    _, _, plans = _run(tmp_path / "plan", {"size_t emit_rev": EMIT_REV}, CALLBACK_SOURCE)
    # The context pointer is captured by the closure; `len` is the slice's.
    assert plans[0].target_signature == (
        "pub fn emit_rev(out: &mut dyn FnMut(i8, u64), idx: u64, buf: &[u8]) -> u64"
    )
    _, good, _ = _run(tmp_path / "good", {"size_t emit_rev": EMIT_REV}, CALLBACK_SOURCE)
    assert good["emit_rev"].status == "passed", good["emit_rev"].reason
    forward = EMIT_REV.replace(".rev()", "")
    _, bad, _ = _run(tmp_path / "bad", {"size_t emit_rev": forward}, CALLBACK_SOURCE)
    assert bad["emit_rev"].status == "failed"
    assert "@" in bad["emit_rev"].first_mismatch["c"]


# A threshold that is no literal of the body: mutation of mined constants
# (300003 +- 1, 3, powers of two) does not reach a = 100001.
MAGIC_SOURCE = """
int magic(int a) {
    if (a * 3 == 300003) return 1;
    return 0;
}
"""

WRONG_MAGIC = "pub fn magic(a: i32) -> i32 { let _ = a; 0 }"


def test_frozen_llm_inputs_close_a_gap_mutation_misses(tmp_path: Path) -> None:
    from safemap.validation import llm_inputs
    from safemap.validation.coverage_guided import guide
    from safemap.validation.unit_harness import build_specs

    project, analysis, units, plans, store = _plan(tmp_path, MAGIC_SOURCE)
    crate = store.path("final/rust")
    outcomes = synthesize_units(
        analysis, units, plans, crate, store, project_name="proj", source_files=project.c_files,
        client=StaticLLMClient({"int magic": WRONG_MAGIC}), max_repair_attempts=0,
    )
    compiled = [item.unit_id for item in outcomes if item.status == "compiled"]
    c_file = Path(project.c_files[0])

    # Generation sees only the C function; out-of-range and mistyped inputs are refused.
    specs, _ = build_specs(c_file, analysis.functions, plans, analysis.structs, compiled, cases=200, seed=3)
    guide(specs, c_file, tmp_path / "cov", [], 3)
    reply = '```json\n[{"a": 100001}, {"a": "x"}, {"a": 99999999999}, {"a": 7}]\n```'
    client = StaticLLMClient({"int magic": reply})
    frozen = llm_inputs.generate(specs, client, c_file, tmp_path / "gen", [], 3, threshold=1.01, rounds=1)
    entry = frozen[llm_inputs.input_key(c_file, "magic")]
    assert entry["inputs"] == [{"a": 100001}]  # the only one reaching a new edge
    assert entry["edges_after"] > entry["edges_before"]

    def run(extra):
        return next(iter(validate_units(
            c_file, crate, tmp_path / f"v{bool(extra)}", analysis.functions, plans, analysis.structs,
            compiled, cases=200, seed=3, extra_inputs=extra,
        ).values()))

    assert run(None).status == "passed"  # the gap
    closed = run(frozen)
    assert closed.status == "failed" and closed.llm_cases == 1
    assert closed.generator.endswith("+llm-inputs")
    # Another signature (or source) gets none.
    entry["signature"] = "pub fn magic(a: i64) -> i32"
    assert run(frozen).status == "passed"


def test_behavior_samples_keep_the_first_that_passes_feedback(tmp_path: Path) -> None:
    source = """
int clamp_add(int a, int b) {
    int total = a + b;
    if (total > 50) return 50;
    return total;
}
"""
    project, analysis, units, plans, store = _plan(tmp_path, source)
    crate = store.path("final/rust")
    seen = []

    class Client(StaticLLMClient):
        def generate(self, prompt, system_prompt=None, **kwargs):
            seen.append(kwargs.get("temperature"))
            return super().generate(prompt, system_prompt)

    def check(plan):
        return validate_units(
            Path(project.c_files[0]), crate, store.path(f"validation/feedback/{len(seen)}"),
            analysis.functions, [plan], analysis.structs, [plan.unit_id], cases=200, seed=11,
        ).get(plan.unit_id)

    outcomes = synthesize_units(
        analysis, units, plans, crate, store, project_name="proj", source_files=project.c_files,
        client=Client([WRONG_CLAMP, CORRECT_CLAMP, WRONG_CLAMP]), max_repair_attempts=0,
        behavior_check=check, max_behavior_retries=0, behavior_samples=3, sample_temperature=0.7,
    )
    outcome = next(item for item in outcomes if item.function == "clamp_add")
    assert outcome.status == "compiled" and outcome.rust_code == CORRECT_CLAMP
    assert outcome.samples == 2 and seen == [None, 0.7]  # stops at the first pass
    assert (store.path("prompts") / f"{outcome.unit_id}_sample1_synthesis.txt").exists()


def test_behavior_samples_fall_back_to_the_fewest_mismatches(tmp_path: Path) -> None:
    source = """
int clamp_add(int a, int b) {
    int total = a + b;
    if (total > 50) return 50;
    return total;
}
"""
    project, analysis, units, plans, store = _plan(tmp_path, source)
    crate = store.path("final/rust")
    always_wrong = "pub fn clamp_add(a: i32, b: i32) -> i32 { a.wrapping_sub(b).wrapping_add(1000) }"

    def check(plan):
        return validate_units(
            Path(project.c_files[0]), crate, store.path("validation/feedback"),
            analysis.functions, [plan], analysis.structs, [plan.unit_id], cases=200, seed=11,
        ).get(plan.unit_id)

    outcomes = synthesize_units(
        analysis, units, plans, crate, store, project_name="proj", source_files=project.c_files,
        client=StaticLLMClient([always_wrong, WRONG_CLAMP]), max_repair_attempts=0,
        behavior_check=check, max_behavior_retries=0, behavior_samples=2,
    )
    outcome = next(item for item in outcomes if item.function == "clamp_add")
    assert outcome.samples == 2 and outcome.rust_code == WRONG_CLAMP


def test_behavior_samples_stop_on_a_verdict_about_the_c_side(tmp_path: Path) -> None:
    from safemap.validation.unit_harness import UnitBehavior

    source = """
int clamp_add(int a, int b) {
    int total = a + b;
    if (total > 50) return 50;
    return total;
}
"""
    project, analysis, units, plans, store = _plan(tmp_path, source)
    calls = []

    def check(plan):  # undefined behavior on most inputs: no sample can change this
        calls.append(plan.unit_id)
        return UnitBehavior(plan.unit_id, plan.function, "insufficient_defined_inputs")

    outcomes = synthesize_units(
        analysis, units, plans, store.path("final/rust"), store, project_name="proj",
        source_files=project.c_files, client=StaticLLMClient([WRONG_CLAMP, CORRECT_CLAMP]),
        max_repair_attempts=0, behavior_check=check, max_behavior_retries=2, behavior_samples=3,
    )
    outcome = next(item for item in outcomes if item.function == "clamp_add")
    assert outcome.samples == 1 and len(calls) == 1 and outcome.rust_code == WRONG_CLAMP


BLOCK_SOURCE = """
#include <stdint.h>
#include <string.h>
#define BLOCK 16

void xor_block(uint8_t *buf, const uint8_t *key) {
    uint8_t i;
    for (i = 0; i < BLOCK; ++i) buf[i] ^= key[i];
}

struct ctx { uint8_t iv[BLOCK]; };

void set_iv(struct ctx *c, const uint8_t *iv) {
    memcpy(c->iv, iv, BLOCK);
}
"""

XOR_BLOCK = """pub fn xor_block(buf: &mut [u8; 16], key: &[u8; 16]) -> () {
    for i in 0..16 { buf[i] ^= key[i]; }
}"""

# Skips the last byte: only the printed buffer shows it.
WRONG_XOR_BLOCK = """pub fn xor_block(buf: &mut [u8; 16], key: &[u8; 16]) -> () {
    for i in 0..15 { buf[i] ^= key[i]; }
}"""


def test_constant_bounded_buffers_become_fixed_arrays(tmp_path: Path) -> None:
    _, _, _, plans, _ = _plan(tmp_path / "plan", BLOCK_SOURCE)
    plan = {item.function: item for item in plans}
    assert plan["xor_block"].target_signature == \
        "pub fn xor_block(buf: &mut [u8; 16], key: &[u8; 16]) -> ()", plan["xor_block"].reason
    # memcpy with a constant size: 16 bytes, not a `&str` read up to a NUL.
    assert "iv: &[u8; 16]" in plan["set_iv"].target_signature
    _, good, _ = _run(tmp_path / "good", {"void xor_block": XOR_BLOCK}, BLOCK_SOURCE)
    assert good["xor_block"].status == "passed", good["xor_block"].reason
    assert good["xor_block"].undefined_cases == 0
    _, bad, _ = _run(tmp_path / "bad", {"void xor_block": WRONG_XOR_BLOCK}, BLOCK_SOURCE)
    assert bad["xor_block"].status == "failed"


STRING_EDIT_SOURCE = """
#include <stdio.h>
#include <string.h>

static void append_num(char *str, int x, char *sep) {
    char buf[32] = {0};
    if (sep == NULL) sprintf(buf, "%d", x);
    else sprintf(buf, "%s%d", sep, x);
    strcat(str, buf);
}

int cut(char *str, int begin, int len) {
    size_t l = strlen(str);
    if (begin < 0 || len < 0 || begin > (int)l) return -1;
    if (begin + len > (int)l) len = l - begin;
    memmove(str + begin, str + begin + len, l - len + 1 - begin);
    return len;
}

char *alias(char *s) { return s; }
"""

APPEND_NUM = """pub fn append_num(str: &mut String, x: i32, sep: Option<&str>) -> () {
    match sep {
        None => str.push_str(&x.to_string()),
        Some(sep) => { str.push_str(sep); str.push_str(&x.to_string()); }
    }
}"""

# Ignores the separator.
WRONG_APPEND_NUM = """pub fn append_num(str: &mut String, x: i32, sep: Option<&str>) -> () {
    let _ = sep;
    str.push_str(&x.to_string());
}"""


def test_strings_edited_in_place_become_mut_string(tmp_path: Path) -> None:
    _, _, _, plans, _ = _plan(tmp_path / "plan", STRING_EDIT_SOURCE)
    plan = {item.function: item for item in plans}
    assert plan["append_num"].target_signature == \
        "pub fn append_num(str: &mut String, x: i32, sep: Option<&str>) -> ()", plan["append_num"].reason
    assert plan["cut"].target_signature == "pub fn cut(str: &mut String, begin: i32, len: i32) -> i32"
    assert plan["alias"].status != "planned"  # the pointer escapes: not a string edit
    _, good, _ = _run(tmp_path / "good", {"void append_num": APPEND_NUM}, STRING_EDIT_SOURCE)
    assert good["append_num"].status == "passed", good["append_num"].reason
    _, bad, _ = _run(tmp_path / "bad", {"void append_num": WRONG_APPEND_NUM}, STRING_EDIT_SOURCE)
    assert bad["append_num"].status == "failed"


CURSOR_REF_SOURCE = """
#define SKIP_CHAR(str) ((*str)++)

static unsigned int read_num(const char **str) {
    unsigned int i = 0U;
    while (**str >= '0' && **str <= '9') {
        i = i * 10U + (unsigned int)(*((*str)++) - '0');
    }
    return i;
}

/* Hands the cursor on to another cursor function, through a macro. */
unsigned int read_pair(const char **s) {
    unsigned int a = read_num(s);
    if (**s == ',') SKIP_CHAR(s);
    return a * 1000U + read_num(s);
}

static const char *saved;
void keep(const char **s) { saved = *s; s = 0; }
"""

READ_NUM = """pub fn read_num(str: &mut &str) -> u32 {
    let mut i: u32 = 0;
    while let Some(c) = str.bytes().next().filter(|c| c.is_ascii_digit()) {
        i = i.wrapping_mul(10).wrapping_add((c - b'0') as u32);
        *str = &str[1..];
    }
    i
}"""

# Same value, but leaves the cursor one byte short after a number.
WRONG_READ_NUM = """pub fn read_num(str: &mut &str) -> u32 {
    let mut i: u32 = 0;
    let mut n = 0;
    while let Some(c) = str.as_bytes().get(n).copied().filter(|c| c.is_ascii_digit()) {
        i = i.wrapping_mul(10).wrapping_add((c - b'0') as u32);
        n += 1;
    }
    *str = &str[n.saturating_sub(1)..];
    i
}"""


def test_const_char_cursors_become_mut_str_refs(tmp_path: Path) -> None:
    _, _, _, plans, _ = _plan(tmp_path / "plan", CURSOR_REF_SOURCE)
    plan = {item.function: item for item in plans}
    assert plan["read_num"].target_signature == "pub fn read_num(str: &mut &str) -> u32", plan["read_num"].reason
    assert plan["read_pair"].target_signature == "pub fn read_pair(s: &mut &str) -> u32", plan["read_pair"].reason
    assert plan["keep"].status != "planned"  # `s` itself is reassigned: not a cursor use
    _, good, _ = _run(tmp_path / "good", {"static unsigned int read_num": READ_NUM}, CURSOR_REF_SOURCE)
    assert good["read_num"].status == "passed", good["read_num"].reason
    _, bad, _ = _run(tmp_path / "bad", {"static unsigned int read_num": WRONG_READ_NUM}, CURSOR_REF_SOURCE)
    assert bad["read_num"].status == "failed"


def test_signature_check_ignores_lifetime_annotations():
    """parson's json_object_getn_value (bundle_run2): the planned signature needs a
    lifetime to compile, and the model's `<'a>` version was refused 12 times."""
    from safemap.translation.signature_generator import call_interface

    planned = "pub fn get(object: Option<&json_object_t>, name: Option<&str>) -> Option<&json_value_t>"
    written = "pub fn get<'a>(object: Option<&'a json_object_t>, name: Option<&str>) -> Option<&'a json_value_t>"
    assert call_interface(written) == call_interface(planned)
    assert call_interface("pub fn f<'a, T>(x: &'a T)") == call_interface("pub fn f<T>(x: &T)")
    assert call_interface("pub fn f(x: &mut i32)") != call_interface("pub fn f(x: &i32)")


def test_huge_embedded_array_is_not_harnessable(tmp_path: Path) -> None:
    """A thousand inputs of a 1 MB struct member filled the memory."""
    from safemap.validation.unit_harness import MAX_ARRAY_ELEMENTS, build_specs
    outcomes = []
    for size in (MAX_ARRAY_ELEMENTS, 1024 * 1024):
        work = tmp_path / str(size)
        work.mkdir()
        source = f"struct S {{ int id; char stack[{size}]; }};\nint id_of(struct S *s) {{ return s->id; }}\n"
        project, analysis, _, plans, _ = _plan(work, source)
        planned = [p.unit_id for p in plans if p.status == "planned"]
        specs, refused = build_specs(Path(project.c_files[0]), analysis.functions, plans, analysis.structs,
                                     planned, cases=2, seed=3)
        outcomes.append((len(specs), [r.status for r in refused.values()]))
    assert outcomes == [(1, []), (0, ["not_harnessable"])]
