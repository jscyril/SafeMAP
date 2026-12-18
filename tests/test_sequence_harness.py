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
    plans = create_migration_plans(analysis, units)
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
