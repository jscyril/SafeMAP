import json
from pathlib import Path

from safemap.analysis.c_analyzer import analyze_c_project
from safemap.analysis.dependency_graph import create_translation_units
from safemap.artifacts import ArtifactStore
from safemap.ingestion.project_loader import ingest_project
from safemap.llm.client import StaticLLMClient
from safemap.translation.migration_planner import create_migration_plans
from safemap.translation.unit_synthesis import TYPE_UNIT_MARKER, order_plans, synthesize_units

FIXTURE = Path(__file__).parent / "fixtures" / "handles" / "lib.c"

TYPES = """#[derive(Debug, Clone, PartialEq)]
pub enum ValKind { Int(i32), Double(f64) }

#[derive(Debug, Clone, PartialEq)]
pub struct val { pub kind: ValKind }

#[derive(Debug)]
pub struct bag { pub items: Vec<Box<val>> }"""

VAL_INT = """pub fn val_int(i: i32) -> Option<Box<val>> {
    Some(Box::new(val { kind: ValKind::Int(i) }))
}"""

# atoi is strtol cast to int: saturate at the i64 range, then truncate.
VAL_PARSE = """pub fn val_parse(s: Option<&str>) -> Option<Box<val>> {
    let b = s?.as_bytes();
    if b.is_empty() || !(b[0].is_ascii_digit() || b[0] == b'-') { return None; }
    let neg = b[0] == b'-';
    let mut i = if neg { 1 } else { 0 };
    let mut v: i64 = 0;
    let mut over = false;
    while i < b.len() && b[i].is_ascii_digit() {
        if !over {
            match v.checked_mul(10).and_then(|x| x.checked_add((b[i] - b'0') as i64)) {
                Some(x) => v = x,
                None => over = true,
            }
        }
        i += 1;
    }
    let r: i64 = if over { if neg { i64::MIN } else { i64::MAX } } else if neg { -v } else { v };
    val_int(r as i32)
}"""

BAG_NEW = """pub fn bag_new() -> Option<Box<bag>> {
    Some(Box::new(bag { items: Vec::new() }))
}"""

VAL_INIT = """pub fn val_init(i: i32) -> Result<val, i32> {
    if i < 0 { return Err(-1); }
    Ok(val { kind: ValKind::Int(i) })
}"""

VAL_TAG = """pub fn val_tag(v: &val) -> i32 {
    match v.kind { ValKind::Int(_) => 0, ValKind::Double(_) => 1 }
}"""

VAL_GET_INT = """pub fn val_get_int(v: &val) -> i32 {
    match v.kind { ValKind::Int(i) => i, _ => 0 }
}"""

VAL_IS_INT = """pub fn val_is_int(v: Option<&val>) -> bool {
    matches!(v, Some(val { kind: ValKind::Int(_) }))
}"""

BAG_COUNT = """pub fn bag_count(b: &bag) -> i32 {
    b.items.len() as i32
}"""

VAL_SET_DOUBLE = """pub fn val_set_double(v: &mut val, d: f64) -> () {
    v.kind = ValKind::Double(d);
}"""

BAG_AT = """pub fn bag_at(b: &mut bag, i: i32) -> Option<&mut val> {
    if i < 0 { return None; }
    b.items.get_mut(i as usize).map(|x| &mut **x)
}"""

BAG_ADD = """pub fn bag_add(b: &mut bag, v: Box<val>) -> i32 {
    if b.items.len() >= 2 { return -1; }
    b.items.push(v);
    0
}"""

VAL_FREE = """pub fn val_free(v: Box<val>) -> () {
    drop(v);
}"""

BAG_FREE = """pub fn bag_free(b: Box<bag>) -> () {
    drop(b);
}"""

CORRECT = {
    "struct val *val_int(": VAL_INT,
    "struct val *val_parse(": VAL_PARSE,
    "struct bag *bag_new(": BAG_NEW,
    "int val_init(": VAL_INIT,
    "int val_tag(": VAL_TAG,
    "int val_get_int(": VAL_GET_INT,
    "int val_is_int(": VAL_IS_INT,
    "int bag_count(": BAG_COUNT,
    "void val_set_double(": VAL_SET_DOUBLE,
    "struct val *bag_at(": BAG_AT,
    "int bag_add(": BAG_ADD,
    "void val_free(": VAL_FREE,
    "void bag_free(": BAG_FREE,
}

EXTRA_C = """
int add_one(int x) { return x + 1; }
"""
ADD_ONE = """pub fn add_one(x: i32) -> i32 { x.wrapping_add(1) }"""


def _plan(tmp_path: Path, extra: str = ""):
    project_dir = tmp_path / "proj"
    project_dir.mkdir(parents=True)
    (project_dir / "lib.c").write_text(FIXTURE.read_text(encoding="utf-8") + extra, encoding="utf-8")
    store = ArtifactStore.create(tmp_path / "out", "proj")
    project = ingest_project(project_dir, store)
    analysis = analyze_c_project(project)
    units = create_translation_units(analysis)
    plans = create_migration_plans(analysis, units, use_handles=True)
    return project, analysis, units, plans, store


def _synthesize(tmp_path: Path, responses: dict, extra: str = ""):
    project, analysis, units, plans, store = _plan(tmp_path, extra)
    crate = store.path("final/rust")
    outcomes = synthesize_units(
        analysis, units, plans, crate, store,
        project_name="proj", source_files=project.c_files,
        client=StaticLLMClient(responses), max_repair_attempts=0,
    )
    return project, analysis, plans, store, crate, {item.function: item for item in outcomes}


def test_type_unit_is_admitted_and_used(tmp_path):
    *_, store, crate, outcomes = _synthesize(tmp_path, {TYPE_UNIT_MARKER: TYPES, **CORRECT})
    record = json.loads(store.path("synthesis/type_unit.json").read_text())
    assert record["status"] == "admitted"
    assert "pub enum ValKind" in (crate / "src" / "lib.rs").read_text()
    assert {name: item.status for name, item in outcomes.items()} == {
        name: "compiled" for name in outcomes
    }


def test_type_unit_comments_may_say_unsafe(tmp_path):
    """tinyexpr's type unit was refused for a doc comment ("without unsafe casts")."""
    commented = "/// Owned children, without unsafe casts.\n" + TYPES + "\n/* no unsafe here */"
    *_, store, _, _ = _synthesize(tmp_path, {TYPE_UNIT_MARKER: commented, **CORRECT})
    assert json.loads(store.path("synthesis/type_unit.json").read_text())["status"] == "admitted"


def test_type_unit_may_open_with_an_allow_attribute(tmp_path):
    """parson's type unit (bundle_run1) began with #![allow(non_camel_case_types)],
    which is an error once placed after the crate header."""
    allowing = "#![allow(non_camel_case_types)]\n\n" + TYPES
    plain = "struct pt { int x; int y; };\nint pt_sum(struct pt p) { return p.x + p.y; }\n"
    *_, store, crate, _ = _synthesize(tmp_path, {TYPE_UNIT_MARKER: allowing, **CORRECT}, plain)
    assert "pub struct pt" in (crate / "src" / "lib.rs").read_text()
    assert json.loads(store.path("synthesis/type_unit.json").read_text())["status"] == "admitted"


def test_rejected_type_unit_is_asked_once_more_with_the_error(tmp_path):
    """One failed type unit blocked 97 parson units (bundle_run1): it gets one retry."""
    broken = TYPES + "\npub struct Broken { x: Missing }\n"
    responses = {"Your previous answer was rejected": TYPES, TYPE_UNIT_MARKER: broken, **CORRECT}
    *_, store, _, outcomes = _synthesize(tmp_path, responses)
    record = json.loads(store.path("synthesis/type_unit.json").read_text())
    assert record["status"] == "admitted" and record["attempts"] == 2
    retry = store.path("prompts/type_unit_retry.txt").read_text()
    assert "Missing" in retry and "Reply with the corrected Rust items only." in retry


def test_failed_type_unit_blocks_only_handle_units(tmp_path):
    bad = TYPES + "\npub fn sneaky() { unsafe {} }"
    *_, store, crate, outcomes = _synthesize(
        tmp_path, {TYPE_UNIT_MARKER: bad, "int add_one(": ADD_ONE, **CORRECT}, EXTRA_C,
    )
    assert json.loads(store.path("synthesis/type_unit.json").read_text())["status"] == "failed"
    assert outcomes["add_one"].status == "compiled"
    handle = {name: item.status for name, item in outcomes.items() if name != "add_one"}
    assert set(handle.values()) == {"type_unit_failed"}, handle


def test_handle_plans_are_ordered_by_role(tmp_path):
    *_, plans, _ = _plan(tmp_path, EXTRA_C)
    order = [plan.function for plan in order_plans([p for p in plans if p.status == "planned"])]
    assert order[0] == "add_one"
    assert order.index("val_int") < order.index("val_parse") < order.index("val_tag")
    assert order.index("bag_new") < order.index("val_tag")
    assert order.index("val_tag") < order.index("bag_at") < order.index("val_set_double")
    assert order.index("val_set_double") < order.index("val_free") < order.index("bag_free")


def test_callee_of_a_later_role_is_moved_before_its_caller(tmp_path):
    from safemap.models import MigrationPlan

    def plan(name, role, calls=()):
        return MigrationPlan(
            unit_id=name, target_signature="", patterns=[], constraints=[],
            validation_requirements=[], function=name, handle_role=role,
            handle_types=["t"], internal_calls=list(calls),
        )

    order = order_plans([plan("get_str", "observer", ["get_value"]), plan("get_value", "borrower"), plan("new", "constructor")])
    assert [item.function for item in order] == ["new", "get_value", "get_str"]


# ---------------------------------------------------------------- Task 4: sequences

import random  # noqa: E402

import pytest  # noqa: E402

from safemap.validation.sequence_harness import generate_sequences, group_functions  # noqa: E402
from safemap.validation.unit_harness import validate_units  # noqa: E402

CASES, SEED = 150, 3


def _validate(tmp_path: Path, responses: dict, *, reject=(), unit_ids=None, cases=CASES):
    project, analysis, plans, store, crate, outcomes = _synthesize(
        tmp_path, {TYPE_UNIT_MARKER: TYPES, **responses},
    )
    for plan in plans:
        if plan.function in reject:
            plan.status = "rejected"
    compiled = [item.unit_id for item in outcomes.values() if item.status == "compiled"]
    work = store.path("validation/units")
    behavior = validate_units(
        Path(project.c_files[0]), crate, work, analysis.functions, plans, analysis.structs,
        unit_ids if unit_ids is not None else compiled, cases=cases, seed=SEED,
    )
    by_unit = {plan.unit_id: plan.function for plan in plans}
    return {by_unit[unit]: item for unit, item in behavior.items()}, work, plans, analysis, crate


@pytest.fixture(scope="module")
def correct_run(tmp_path_factory):
    # More sequences than the fault tests: rare paths (a full bag) must show up.
    return _validate(tmp_path_factory.mktemp("correct"), CORRECT, cases=400)


def _transcript(work: Path) -> str:
    return (work / "sequences" / "transcript.txt").read_text()


def _status(results):
    return {name: item.status for name, item in results.items()}


def test_correct_handle_library_is_accepted(correct_run):
    results, *_ = correct_run
    assert set(_status(results).values()) == {"passed"}, {
        name: (item.status, item.reason) for name, item in results.items()
    }
    for name, item in results.items():
        assert item.harness == "sequence" and item.sequences > 0, name
    assert results["val_free"].no_observable_output is True
    assert results["bag_free"].no_observable_output is True
    assert results["val_tag"].no_observable_output is False
    assert results["val_tag"].edges > 0 and results["val_tag"].edges_covered > 0


def test_wrong_getter_blames_only_the_getter(tmp_path):
    wrong = VAL_GET_INT.replace("ValKind::Int(i) => i,", "ValKind::Int(_) => 0,")
    results, *_ = _validate(tmp_path, {**CORRECT, "int val_get_int(": wrong})
    status = _status(results)
    assert status["val_get_int"] == "failed"
    assert results["val_get_int"].first_mismatch is not None
    for name in ("val_int", "val_tag", "val_set_double", "bag_new", "bag_add", "val_free"):
        assert status[name] == "passed", (name, results[name].reason)


def test_missing_write_blames_only_the_setter(tmp_path):
    wrong = VAL_SET_DOUBLE.replace("v.kind = ValKind::Double(d);", "if let ValKind::Double(x) = &mut v.kind { *x = d; }")
    results, *_ = _validate(tmp_path, {**CORRECT, "void val_set_double(": wrong})
    status = _status(results)
    assert status["val_set_double"] == "failed"
    for name in ("val_int", "val_tag", "val_get_int", "bag_at", "val_free"):
        assert status[name] == "passed", (name, results[name].reason)


def test_wrong_constructor_blames_its_sequences(tmp_path):
    # Visible to several observers (tag, payload, is_int): no single removal explains it.
    wrong = VAL_INT.replace("ValKind::Int(i)", "ValKind::Double(i as f64)")
    results, *_ = _validate(tmp_path, {**CORRECT, "struct val *val_int(": wrong})
    status = _status(results)
    assert status["val_int"] == "failed"
    assert status["val_parse"] == "failed"  # calls val_int


def test_constructor_whose_own_result_differs_takes_the_blame_alone(tmp_path):
    """parson (bundle_run3): json_parse_string_with_comments("0x32") built a value
    where C returned NULL, and every getter in those sequences was failed."""
    wrong = VAL_PARSE.replace("if b.is_empty() || !(b[0].is_ascii_digit() || b[0] == b'-')", "if b.is_empty()")
    assert wrong != VAL_PARSE
    results, *_ = _validate(tmp_path, {**CORRECT, "struct val *val_parse(": wrong})
    status = _status(results)
    assert status["val_parse"] == "failed"
    for name in ("val_int", "val_tag", "val_get_int", "val_is_int", "val_free", "bag_add"):
        assert status[name] == "passed", (name, results[name].reason)


def test_consumer_moves_ownership(correct_run):
    results, work, *_ = correct_run
    assert results["bag_add"].status == "passed"
    assert results["bag_add"].undefined_cases == 0
    # A third add on one bag: C returns -1 and keeps ownership, Rust drops the Box.
    assert any(
        line.count("\x1fbag_add 0") == 2 and "\x1fbag_add -1" in line
        for line in _transcript(work).splitlines()
    )


def test_initializer_is_a_constructor(correct_run):
    results, work, *_ = correct_run
    assert results["val_init"].status == "passed"
    assert "\x1fval_init err -1" in _transcript(work)


def test_null_constructor_results_are_skipped(correct_run):
    results, work, *_ = correct_run
    text = _transcript(work)
    assert "\x1fval_parse NULL" in text and " SKIP" in text
    assert "\x1fval_parse +" in text
    assert results["val_parse"].status == "passed"


def test_refused_constructor_makes_users_untestable(tmp_path):
    results, *_ = _validate(tmp_path, CORRECT, reject=("val_int", "val_parse", "val_init"))
    status = _status(results)
    assert status["val_tag"] == "untestable_no_constructor"
    assert status["val_set_double"] == "untestable_no_constructor"
    assert status["bag_count"] == "passed"


def test_single_unit_validation_finds_group_in_crate(tmp_path, correct_run):
    _, _, plans, *_ = correct_run
    unit = next(plan.unit_id for plan in plans if plan.function == "val_tag")
    results, *_ = _validate(tmp_path, CORRECT, unit_ids=[unit])
    assert list(results) == ["val_tag"]
    assert results["val_tag"].status == "passed"


def test_borrowed_handle_mutated_within_step(correct_run):
    results, _, plans, analysis, crate = correct_run
    group = group_functions(plans, {f.name: f for f in analysis.functions}, crate)
    sequences = generate_sequences(group, random.Random(f"{SEED}:seq:test"), CASES)
    assert any(
        later.function == "val_set_double" and later.args["v"] == call.target
        for sequence in sequences
        for i, call in enumerate(sequence.calls) if call.function == "bag_at"
        for later in sequence.calls[i + 1:]
    )
    assert results["bag_at"].status == "passed" and results["val_set_double"].status == "passed"


def test_null_result_does_not_exercise_its_constructor(correct_run):
    from safemap.validation.sequence_harness import Call, Sequence, _exercised

    _, _, plans, analysis, crate = correct_run
    group = group_functions(plans, {f.name: f for f in analysis.functions}, crate)
    sequence = Sequence(
        [Call("val_parse", {"s": "x"}, target=0), Call("val_is_int", {"v": 0})],
        vars={0: ("val", "heap")},
    )
    assert _exercised(group, sequence, "\x1fval_parse NULL \x1fval_is_int 0")["val_parse"] is False
    assert _exercised(group, sequence, "\x1fval_parse + \x1fval_is_int 1")["val_parse"] is True


def test_observing_the_parent_does_not_exercise_a_borrowed_mutation(correct_run):
    from safemap.validation.sequence_harness import Call, Sequence, _exercised

    _, _, plans, analysis, crate = correct_run
    group = group_functions(plans, {f.name: f for f in analysis.functions}, crate)
    calls = [
        Call("bag_new", {}, target=0),
        Call("bag_at", {"b": 0, "i": 0}, target=1),
        Call("val_set_double", {"v": 1, "d": 1.5}, parent=1),
        Call("bag_count", {"b": 0}),
    ]
    sequence = Sequence(calls, vars={0: ("bag", "heap"), 1: ("val", "borrow_mut")}, sources={1: 0})
    line = "\x1fbag_new + \x1fbag_at + \x1fval_set_double \x1fbag_count 1"
    assert _exercised(group, sequence, line)["val_set_double"] is False
    calls.insert(3, Call("val_tag", {"v": 1}, parent=1))
    line = "\x1fbag_new + \x1fbag_at + \x1fval_set_double \x1fval_tag 1 \x1fbag_count 1"
    assert _exercised(group, sequence, line)["val_set_double"] is True


def test_sequence_feedback_is_readable(tmp_path):
    from safemap.translation.unit_synthesis import behavior_feedback

    wrong = VAL_GET_INT.replace("ValKind::Int(i) => i,", "ValKind::Int(_) => 0,")
    results, *_ = _validate(tmp_path, {**CORRECT, "int val_get_int(": wrong})
    text = behavior_feedback(results["val_get_int"])
    assert "\x1f" not in text and "@val_get_int" in text
    assert "call sequence" in text and "h0 = " in text


def test_borrow_chains_of_one_type_stay_shallow():
    """A borrower returning its own type (parson's json_value_get_parent) nested
    without bound; the Rust rendering doubles per level (7-9 MB harnesses)."""
    import random
    from safemap.validation.sequence_harness import MAX_BORROW_DEPTH, Group, _Fn, _Param, generate_sequences

    def fn(name, role, params, returns, ret_type="", ret_mut=False):
        return _Fn(name, role, None, None, params, returns, value="i32", ret_type=ret_type, ret_mut=ret_mut)

    v = lambda mode: [_Param("v", "handle", "val", mode)]
    group = Group({
        "make": fn("make", "constructor", [], "ctor", "val"),
        "parent": fn("parent", "borrower", v("mut"), "borrow", "val", ret_mut=True),
        "tag": fn("tag", "observer", v("ref"), "scalar"),
        "drop": fn("drop", "destructor", v("box"), "unit"),
    }, {}, {"val"})
    for sequence in generate_sequences(group, random.Random(3), 2000):
        depth = {}
        for index, call in enumerate(sequence.calls):
            if call.function == "parent":
                depth[index] = 1 + depth.get(call.parent, 0) if call.parent is not None else 1
        assert max(depth.values(), default=0) <= MAX_BORROW_DEPTH


def test_each_rust_sequence_is_its_own_function(correct_run):
    """rustc's memory grows with function size: 1000 sequences in one match
    took 5-8 GB on parson. One small function per sequence."""
    import random
    from safemap.validation.sequence_harness import _SequenceSpec, generate_sequences

    _, _, plans, analysis, crate = correct_run
    group = group_functions(plans, {f.name: f for f in analysis.functions}, crate)
    sequences = generate_sequences(group, random.Random(1), 30)
    rust = _SequenceSpec(group, sequences, "sequences").render_rust(0, "lib")
    assert rust.count("fn sm_s") == 30
    dispatch = rust[rust.index("pub fn sm_unit_0"):]
    assert "push_str" not in dispatch


def test_type_unit_prompt_names_structs_the_crate_already_defines(tmp_path):
    """tinyexpr's type unit (bundle_run1) redefined `state`, a plain struct in the prelude."""
    plain = "struct pt { int x; int y; };\nint pt_sum(struct pt p) { return p.x + p.y; }\n"
    *_, store, _, _ = _synthesize(tmp_path, {TYPE_UNIT_MARKER: TYPES, **CORRECT}, plain)
    prompt = store.path("prompts/type_unit.txt").read_text()
    assert "Already defined in the crate (use them, do not redefine): `pt`" in prompt
