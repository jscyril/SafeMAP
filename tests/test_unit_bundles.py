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
