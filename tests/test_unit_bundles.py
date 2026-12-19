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
    assert {m.function: m.is_static for m in plan.members} == {"node_free": False, "node_free_children": True}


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


# ---------------------------------------------------------------- validation

def test_merge_passes_only_when_all_members_pass():
    from safemap.validation.members import merge_members
    from safemap.validation.unit_harness import UnitBehavior

    ok = UnitBehavior("u#a", "a", "passed", "", defined_cases=3, matched=3)
    also = UnitBehavior("u#c", "c", "passed", "", defined_cases=2, matched=2, harness="sequence")
    bad = UnitBehavior("u#b", "b", "failed", "differs", defined_cases=3, mismatched=1,
                       first_mismatch={"inputs": {}, "c": "1", "rust": "2"})
    merged = merge_members("u", {"u#a": ok, "u#c": also, "x#a": bad})
    assert merged.status == "passed" and merged.unit_id == "u"
    assert merged.defined_cases == 5 and merged.harness == "sequence"
    merged = merge_members("u", {"u#a": ok, "u#b": bad})
    assert merged.status == "failed" and merged.reason == "b: differs" and merged.unit_id == "u"
    assert merged.first_mismatch == bad.first_mismatch
    assert merge_members("u", {"x#a": ok}) is None


def test_static_member_never_called_alone_is_tested_through_its_callers():
    """parson's json_array_free (bundle_run2): only json_value_free can reach it."""
    from safemap.validation.members import merge_members
    from safemap.validation.unit_harness import UnitBehavior

    ok = UnitBehavior("u#free", "free", "passed", "matched", defined_cases=3, matched=3)
    unseen = UnitBehavior("u#inner", "inner", "not_exercised", "Never called in a generated sequence")
    bad = UnitBehavior("u#inner", "inner", "failed", "differs", mismatched=1)
    merged = merge_members("u", {"u#free": ok, "u#inner": unseen}, static={"inner"})
    assert merged.status == "passed" and merged.caller_tested == ["inner"]
    assert "inner: tested through its callers" in merged.reason
    # A public member must be exercised itself; a static one must not fail.
    assert merge_members("u", {"u#free": ok, "u#inner": unseen}).status == "not_exercised"
    assert merge_members("u", {"u#free": ok, "u#inner": bad}, static={"inner"}).status == "failed"
    # Some member has to pass.
    assert merge_members("u", {"u#inner": unseen}, static={"inner"}).status == "not_exercised"


def test_expand_members_keeps_single_units_and_splits_groups(tmp_path):
    from safemap.validation.members import expand_members

    keyed = _plans(tmp_path)
    plans = list({id(p): p for p in keyed.values()}.values())
    expanded = {p.unit_id: p for p in expand_members(plans)}
    group = keyed["node_free"]
    assert f"{group.unit_id}#node_free" in expanded and f"{group.unit_id}#node_free_children" in expanded
    member = expanded[f"{group.unit_id}#node_free_children"]
    assert member.function == "node_free_children" and member.handle_role == "mutator" and not member.members
    single = keyed["node_value"]
    assert expanded[single.unit_id] is single


def test_bundles_end_to_end(tmp_path):
    from safemap.config import SafeMapConfig
    from safemap.llm.client import StaticLLMClient
    from safemap.pipeline import run_pipeline
    from safemap.translation.unit_synthesis import TYPE_UNIT_MARKER

    project = tmp_path / "bundles"
    project.mkdir()
    (project / "lib.c").write_text(FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
    config = SafeMapConfig()
    config.translation.engine = "unit"
    config.translation.use_c2rust = False
    config.translation.use_llm = True
    config.translation.max_behavior_retries = 1
    config.translation.handle_sequences = True
    config.translation.unit_bundles = True
    config.validation.run_clippy = False
    config.validation.differential_test_inputs = 150
    store = run_pipeline(project, tmp_path / "results", config, StaticLLMClient({TYPE_UNIT_MARKER: TYPES, **CORRECT}))
    metrics = store.read_json("reports/metrics.json")
    unit_of = {}
    for path in store.path("plans").glob("unit_*.json"):
        plan = store.read_json(f"plans/{path.stem}.json")
        unit_of[plan["function"]] = path.stem
        for member in plan["members"]:
            unit_of[member["function"]] = path.stem
    accepted = set(metrics["fully_safe_accepted_unit_ids"])
    outcomes = metrics["unit_outcomes"]
    assert unit_of["is_even"] in accepted, outcomes
    assert unit_of["is_even"] in metrics["recursive_group_unit_ids"]
    assert unit_of["node_pair"] in accepted, outcomes
    assert unit_of["node_free"] in accepted, outcomes  # the destructor group, through sequences
    assert unit_of["node_add_child"] in accepted, outcomes  # calls the helper node_pair wrote
    assert outcomes[unit_of["node_make"]] == "bundled"
    assert metrics["bundled_unit_ids"] == [unit_of["node_make"]]
    assert unit_of["node_make"] not in accepted
    assert outcomes[unit_of["next_id"]] != "accepted"


def test_group_feedback_names_the_failing_member(tmp_path):
    from safemap.translation.unit_synthesis import feedback_for
    from safemap.validation.unit_harness import UnitBehavior

    group = _plans(tmp_path)["is_even"]
    bad = UnitBehavior(group.unit_id, "is_odd", "failed", "is_odd: differs", defined_cases=3, mismatched=1,
                       first_mismatch={"inputs": {"n": 1}, "c": "1", "rust": "0"})
    assert feedback_for(group, bad).startswith("In `is_odd`: ")
    single = _plans(tmp_path)["node_value"]
    assert not feedback_for(single, bad).startswith("In ")


# ---------------------------------------------------------------- final review fixes

def _bare(name, role="", calls=(), members=(), helpers=(), status="planned"):
    from safemap.models import MemberPlan, MigrationPlan

    return MigrationPlan(
        unit_id=f"u_{name}", target_signature="", patterns=[], constraints=[],
        validation_requirements=[], function=name, handle_role=role, handle_types=["t"] if role else [],
        internal_calls=list(calls), status=status, bundled_helpers=list(helpers),
        members=[MemberPlan(m, "", "planned", handle_role=role) for m in members],
    )


def test_caller_of_a_non_first_group_member_waits_for_the_group():
    """parson: the destructor group (first member json_array_free) was ordered
    after 29 callers of json_value_free, which all ended dependency_missing."""
    from safemap.translation.unit_synthesis import order_plans

    group = _bare("array_free", "destructor", members=["array_free", "value_free"])
    caller = _bare("set_value", "mutator", calls=["value_free"])
    order = [p.function for p in order_plans([caller, group, _bare("make", "constructor")])]
    assert order.index("array_free") < order.index("set_value")


def test_callee_of_a_bundled_helper_comes_before_the_caller():
    """parson: json_value_init_object bundles json_object_make, which calls json_object_init."""
    from safemap.translation.unit_synthesis import order_plans

    helper = _bare("object_make", calls=["object_init"], status="rejected")
    init = _bare("object_init", "mutator")
    caller = _bare("init_object", "constructor", helpers=["object_make"])
    order = [p.function for p in order_plans([caller, init], [caller, init, helper])]
    assert order.index("object_init") < order.index("init_object")


def test_a_refused_group_is_never_bundled(tmp_path):
    """walk_a (aliasing refusal) and walk_b (global state) recurse into each
    other: the group is refused for walk_b, so api must not bundle walk_a."""
    source = """
static int counter;
static int walk_b(int *a, int *b, int n);
static int walk_a(int *a, int *b, int n) { if (n <= 0) return *a; *a += *b; return walk_b(a, b, n - 1); }
static int walk_b(int *a, int *b, int n) { counter++; if (n <= 0) return *b; *b += *a; return walk_a(a, b, n - 1); }
int api(int n) { int x = 1, y = 2; return walk_a(&x, &y, n); }
"""
    plans = _plans_from(tmp_path, source)
    assert plans["walk_a"].status != "planned"
    assert plans["api"].bundled_helpers == []
    assert "walk_a" in plans["api"].internal_calls


def test_helper_calling_a_safety_refused_function_is_not_bundled(tmp_path):
    source = FIXTURE.read_text(encoding="utf-8") + """
static struct node *node_tagged(struct node *parent, int v) {
    struct node *n = node_make(parent, v);
    if (n != NULL) n->value = bump();
    return n;
}
struct node *node_with_id(int v) {
    struct node *n = malloc(sizeof(struct node));
    if (n == NULL) return NULL;
    n->value = v; n->parent = NULL;
    n->child = node_tagged(n, v);
    return n;
}
"""
    plans = _plans_from(tmp_path, source)
    assert plans["node_with_id"].bundled_helpers == []
    assert "node_tagged" in plans["node_with_id"].internal_calls


def _plans_from(tmp_path: Path, source: str) -> dict:
    project = tmp_path / "proj"
    project.mkdir(parents=True, exist_ok=True)
    (project / "lib.c").write_text(source, encoding="utf-8")
    analysis = analyze_c_project(ingest_project(project, ArtifactStore.create(tmp_path / "out", "proj")))
    keyed = {}
    for plan in create_migration_plans(analysis, create_translation_units(analysis), use_handles=True, use_bundles=True):
        keyed[plan.function] = plan
        for member in plan.members:
            keyed[member.function] = plan
    return keyed


def test_bundle_calls_get_a_bundle_system_prompt(tmp_path, monkeypatch):
    from safemap.llm.client import StaticLLMClient
    from safemap.llm.prompts import BUNDLE_SYSTEM_PROMPT, SYNTHESIS_SYSTEM_PROMPT

    systems = {}
    original = StaticLLMClient.generate

    def record(self, prompt, system_prompt=None, **kwargs):
        if "Translate these C functions" in prompt:
            systems["bundle"] = system_prompt
        elif "Translate this C function" in prompt:
            systems["single"] = system_prompt
        return original(self, prompt, system_prompt, **kwargs)

    monkeypatch.setattr(StaticLLMClient, "generate", record)
    _synthesize(tmp_path, CORRECT)
    assert systems["bundle"] == BUNDLE_SYSTEM_PROMPT
    assert systems["single"] == SYNTHESIS_SYSTEM_PROMPT
