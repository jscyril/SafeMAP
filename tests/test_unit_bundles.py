"""Recursive groups as one unit, and refused static helpers bundled into their callers."""
from pathlib import Path

from safemap.analysis.c_analyzer import analyze_c_project
from safemap.analysis.dependency_graph import create_translation_units
from safemap.artifacts import ArtifactStore
from safemap.ingestion.project_loader import ingest_project
from safemap.translation.migration_planner import create_migration_plans

FIXTURE = Path(__file__).parent / "fixtures" / "bundles" / "lib.c"


def _analysis(tmp_path: Path):
    project = tmp_path / "proj"
    project.mkdir(parents=True, exist_ok=True)
    (project / "lib.c").write_text(FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
    return analyze_c_project(ingest_project(project, ArtifactStore.create(tmp_path / "out", "proj")))


def _plans(tmp_path: Path, use_bundles: bool = True) -> dict:
    """Plans keyed by every function they cover (a group under each member)."""
    analysis = _analysis(tmp_path)
    plans = create_migration_plans(
        analysis, create_translation_units(analysis), use_handles=True, use_bundles=use_bundles,
    )
    keyed = {}
    for plan in plans:
        keyed[plan.function] = plan
        for member in plan.members:
            keyed[member.function] = plan
    return keyed


def test_groups_are_off_by_default(tmp_path):
    plans = _plans(tmp_path, use_bundles=False)
    assert all(not p.members and not p.bundled_helpers for p in plans.values())


def test_recursive_pair_is_one_planned_unit(tmp_path):
    plan = _plans(tmp_path)["is_even"]
    assert plan.status == "planned"
    assert [(m.function, m.status) for m in plan.members] == [("is_even", "planned"), ("is_odd", "planned")]
    assert plan.internal_calls == []


def test_destructor_group_plans_its_static_member(tmp_path):
    plan = _plans(tmp_path)["node_free"]
    assert plan.status == "planned"
    assert plan.handle_role == "destructor"  # the latest role among its members
    statuses = {m.function: m.status for m in plan.members}
    assert statuses == {"node_free": "planned", "node_free_children": "planned"}
    signatures = {m.function: m.target_signature for m in plan.members}
    assert signatures["node_free_children"] == "pub fn node_free_children(n: &mut node) -> ()"


def test_refused_static_helper_is_bundled_into_its_callers(tmp_path):
    plans = _plans(tmp_path)
    assert plans["node_make"].status != "planned"
    assert plans["node_pair"].bundled_helpers == ["node_make"]
    assert plans["node_add_child"].bundled_helpers == ["node_make"]


def test_global_state_helper_is_not_bundled(tmp_path):
    plans = _plans(tmp_path)
    assert plans["next_id"].bundled_helpers == []
    assert "bump" in plans["next_id"].internal_calls


def test_static_is_detected(tmp_path):
    functions = _analysis(tmp_path).functions
    assert {f.name for f in functions if f.is_static} == {"node_make", "node_free_children", "bump"}


def test_static_fallback_reads_the_definition():
    from safemap.analysis.c_analyzer import _regex_is_static

    assert _regex_is_static("static int bump(void) {", "bump", "")
    assert not _regex_is_static("int next_id(void) {", "next_id", "")
    # Declared static earlier, defined without the keyword: still internal.
    assert _regex_is_static("int helper(void) {", "helper", "static int helper(void);\nint helper(void) {}")


# ---------------------------------------------------------------- synthesis

TYPES = "pub struct node { pub value: i32, pub child: Option<Box<node>> }"
NODE_NEW = "pub fn node_new(v: i32) -> Option<Box<node>> { Some(Box::new(node { value: v, child: None })) }"
NODE_VALUE = "pub fn node_value(n: &node) -> i32 { n.value }"
NODE_DEPTH = """pub fn node_depth(n: &node) -> i32 {
    let mut depth = 0;
    let mut current = n;
    while let Some(child) = current.child.as_deref() {
        current = child;
        depth += 1;
    }
    depth
}"""
NODE_MAKE = "fn node_make(v: i32) -> Option<Box<node>> { Some(Box::new(node { value: v, child: None })) }"
NODE_PAIR = """pub fn node_pair(v: i32) -> Option<Box<node>> {
    Some(Box::new(node { value: v, child: node_make(v.wrapping_add(1)) }))
}"""
ADD_CHILD = """pub fn node_add_child(n: &mut node, v: i32) -> i32 {
    if n.child.is_some() { return -1; }
    n.child = node_make(v);
    if n.child.is_none() { -1 } else { 0 }
}"""
FREE_GROUP = """pub fn node_free(n: Box<node>) {
    let mut n = n;
    node_free_children(&mut n);
}

pub fn node_free_children(n: &mut node) {
    if let Some(child) = n.child.take() {
        node_free(child);
    }
}"""
EVEN_ODD = """pub fn is_even(n: i32) -> i32 {
    if n <= 0 { return 1; }
    is_odd(n - 1)
}

pub fn is_odd(n: i32) -> i32 {
    if n <= 0 { return 0; }
    is_even(n - 1)
}"""
CORRECT = {
    "struct node *node_new(": NODE_NEW,
    "int node_value(": NODE_VALUE,
    "int node_depth(": NODE_DEPTH,
    "struct node *node_pair(": NODE_MAKE + "\n\n" + NODE_PAIR,
    "int node_add_child(": ADD_CHILD,
    "void node_free(struct": FREE_GROUP,
    "int is_even(": EVEN_ODD,
}


def _synthesize(tmp_path: Path, responses: dict, use_bundles: bool = True):
    from safemap.llm.client import StaticLLMClient
    from safemap.translation.unit_synthesis import TYPE_UNIT_MARKER, synthesize_units

    project = tmp_path / "proj"
    analysis = _analysis(tmp_path)
    units = create_translation_units(analysis)
    plans = create_migration_plans(analysis, units, use_handles=True, use_bundles=use_bundles)
    store = ArtifactStore.create(tmp_path / "out", "proj")
    crate = store.path("final/rust")
    outcomes = synthesize_units(
        analysis, units, plans, crate, store, project_name="proj",
        source_files=[str(project / "lib.c")],
        client=StaticLLMClient({TYPE_UNIT_MARKER: TYPES, **responses}), max_repair_attempts=0,
    )
    return {item.function: item for item in outcomes}, crate, store, plans


def test_group_response_defines_both_members(tmp_path):
    outcomes, crate, *_ = _synthesize(tmp_path, CORRECT)
    group = next(item for name, item in outcomes.items() if name in {"is_even", "is_odd"})
    assert group.status == "compiled", group.reason
    assert outcomes[next(n for n in outcomes if n in {"node_free", "node_free_children"})].status == "compiled"
    assert "pub fn is_odd" in (crate / "src" / "lib.rs").read_text()


def test_group_missing_a_member_is_refused(tmp_path):
    only_even = EVEN_ODD.split("\n\npub fn is_odd")[0]
    outcomes, *_ = _synthesize(tmp_path, {**CORRECT, "int is_even(": only_even})
    group = next(item for name, item in outcomes.items() if name in {"is_even", "is_odd"})
    assert group.status != "compiled"
    assert "is_odd" in group.reason


def test_helper_is_private_and_defined_once(tmp_path):
    outcomes, crate, *_ = _synthesize(tmp_path, CORRECT)
    assert outcomes["node_pair"].status == "compiled", outcomes["node_pair"].reason
    assert outcomes["node_add_child"].status == "compiled", outcomes["node_add_child"].reason
    source = (crate / "src" / "lib.rs").read_text()
    assert source.count("fn node_make(") == 1 and "pub fn node_make" not in source


def test_public_helper_is_rejected(tmp_path):
    public = "pub " + NODE_MAKE + "\n\n" + NODE_PAIR
    outcomes, *_ = _synthesize(tmp_path, {**CORRECT, "struct node *node_pair(": public})
    assert outcomes["node_pair"].status != "compiled"
    assert "node_make" in outcomes["node_pair"].reason


def test_next_caller_defines_helper_when_first_failed(tmp_path):
    broken = NODE_MAKE + "\n\n" + NODE_PAIR.replace("Some(Box::new", "Some(Box::nwe")
    outcomes, crate, store, _ = _synthesize(
        tmp_path, {**CORRECT, "struct node *node_pair(": broken, "int node_add_child(": NODE_MAKE + "\n\n" + ADD_CHILD},
    )
    assert outcomes["node_pair"].status == "compile_failed"
    assert outcomes["node_add_child"].status == "compiled", outcomes["node_add_child"].reason
    prompt = store.path(f"prompts/{outcomes['node_add_child'].unit_id}_synthesis.txt").read_text()
    assert "node_make" in prompt and "private" in prompt


def test_single_function_prompt_is_unchanged(tmp_path):
    on, _, store_on, _ = _synthesize(tmp_path / "on", CORRECT, use_bundles=True)
    off, _, store_off, _ = _synthesize(tmp_path / "off", CORRECT, use_bundles=False)
    name = f"prompts/{on['node_value'].unit_id}_synthesis.txt"
    on_text = store_on.path(name).read_text().replace(str(tmp_path / "on"), "")
    off_text = store_off.path(name).read_text().replace(str(tmp_path / "off"), "")
    assert on_text == off_text
