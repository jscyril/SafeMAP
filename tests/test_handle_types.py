from pathlib import Path

from safemap.analysis.c_analyzer import analyze_c_project
from safemap.analysis.handle_types import find_handles
from safemap.artifacts import ArtifactStore
from safemap.ingestion.project_loader import ingest_project

FIXTURE = Path(__file__).parent / "fixtures" / "handles" / "lib.c"


def _analyze(tmp_path: Path, source: str | None = None):
    project_dir = tmp_path / "proj"
    project_dir.mkdir(parents=True)
    text = source if source is not None else FIXTURE.read_text(encoding="utf-8")
    (project_dir / "lib.c").write_text(text, encoding="utf-8")
    store = ArtifactStore.create(tmp_path / "out", "proj")
    return analyze_c_project(ingest_project(project_dir, store))


def _handles(tmp_path: Path, source: str | None = None):
    analysis = _analyze(tmp_path, source)
    return find_handles(analysis.functions, analysis.structs, analysis.globals)


def test_fixture_handle_types_and_roles(tmp_path):
    h = _handles(tmp_path)
    assert h.types == {"val", "bag"}
    assert h.roles["val_int"] == "constructor" and h.roles["bag_new"] == "constructor"
    assert h.roles["val_parse"] == "constructor"
    assert h.roles["val_init"] == "initializer"
    assert h.handle_params["val_init"] == {"out": "init"}
    assert h.roles["val_tag"] == "observer" and h.roles["bag_count"] == "observer"
    assert h.roles["val_set_double"] == "mutator"
    assert h.handle_params["val_set_double"] == {"v": "write"}
    assert h.roles["bag_at"] == "borrower" and h.borrowed_from["bag_at"] == "b"
    assert h.handle_params["bag_add"] == {"b": "write", "v": "consume"}
    assert h.roles["bag_add"] == "mutator"
    assert h.roles["val_free"] == "destructor" and h.handle_params["val_free"] == {"v": "free"}
    assert h.roles["bag_free"] == "destructor"


def test_struct_without_constructor_is_not_a_handle(tmp_path):
    source = """
struct node { int value; struct node *next; };
int node_value(const struct node *n) { return n->value; }
"""
    h = _handles(tmp_path, source)
    assert h.types == set()
    assert h.roles.get("node_value", "") == ""


def test_static_storage_return_is_not_a_constructor(tmp_path):
    source = """
struct val { int tag; struct val *parent; };
static struct val pool[4];
struct val *val_pool(int i) { return &pool[i]; }
int val_tag(const struct val *v) { return v->tag; }
"""
    h = _handles(tmp_path, source)
    assert h.roles.get("val_pool", "") == ""
    assert "val" not in h.types


def test_consume_through_callee(tmp_path):
    source = """
#include <stdlib.h>
struct item { int x; struct item *next; };
struct list { struct item *head; };
struct list *list_new(void) { struct list *l = malloc(sizeof *l); l->head = NULL; return l; }
struct item *item_new(int x) { struct item *i = malloc(sizeof *i); i->x = x; i->next = NULL; return i; }
static void link(struct list *l, struct item *i) { i->next = l->head; l->head = i; }
void list_push(struct list *l, struct item *i) { link(l, i); }
"""
    h = _handles(tmp_path, source)
    assert h.handle_params["link"]["i"] == "consume"
    assert h.handle_params["list_push"] == {"l": "write", "i": "consume"}


def test_allocator_hook_global_counts_as_allocation(tmp_path):
    source = """
#include <stdlib.h>
struct box { int v; struct box *next; };
static void *(*box_malloc)(size_t) = malloc;
struct box *box_new(int v) {
    struct box *b = (struct box *)box_malloc(sizeof(struct box));
    if (b == NULL) return NULL;
    b->v = v; b->next = NULL;
    return b;
}
int box_get(const struct box *b) { return b->v; }
"""
    h = _handles(tmp_path, source)
    assert h.types == {"box"}
    assert h.roles["box_new"] == "constructor"
    assert h.roles["box_get"] == "observer"


SHAPES = """
#include <stdlib.h>
#include <stdio.h>
struct val { int tag; struct val *parent; };
struct val *val_new(int t) { struct val *v = malloc(sizeof *v); v->tag = t; v->parent = NULL; return v; }
struct val *val_parent(const struct val *v) { return v ? v->parent : NULL; }
struct val *val_up(const struct val *v, int n) { return val_parent(v); }
struct val *val_copy(const struct val *v) { return val_new(v->tag); }
struct val *val_load(const char *path) {
    FILE *f = fopen(path, "r");
    int t = fgetc(f);
    fclose(f);
    return val_new(t);
}
int val_tag(const struct val *v) { const int *p = &v->tag; return *p; }
"""


def test_ternary_and_forwarded_borrows(tmp_path):
    h = _handles(tmp_path, SHAPES)
    assert h.roles["val_parent"] == "borrower" and h.borrowed_from["val_parent"] == "v"
    assert h.roles["val_up"] == "borrower"


def test_const_parameter_is_read_even_when_address_taken(tmp_path):
    h = _handles(tmp_path, SHAPES)
    assert h.handle_params["val_tag"] == {"v": "read"}
    assert h.roles["val_tag"] == "observer"


def test_handle_producer_taking_a_handle_and_file_io_get_no_role(tmp_path):
    h = _handles(tmp_path, SHAPES)
    assert h.roles["val_copy"] == ""
    assert h.roles["val_load"] == ""
    assert h.roles["val_new"] == "constructor"


def _plans(tmp_path: Path, source: str | None = None):
    from safemap.analysis.dependency_graph import create_translation_units
    from safemap.translation.migration_planner import create_migration_plans

    analysis = _analyze(tmp_path, source)
    return create_migration_plans(analysis, create_translation_units(analysis), use_handles=True)


def test_planner_rows_for_handles(tmp_path):
    plans = _plans(tmp_path)
    by_function = {p.function: p for p in plans}
    rejected = {p.function: p.reason for p in plans if p.status != "planned"}
    sig = {p.function: p.target_signature for p in plans if p.status == "planned"}
    assert not rejected, rejected
    assert sig["val_int"] == "pub fn val_int(i: i32) -> Option<Box<val>>"
    assert sig["val_parse"] == "pub fn val_parse(s: Option<&str>) -> Option<Box<val>>"
    assert sig["bag_new"] == "pub fn bag_new() -> Option<Box<bag>>"
    assert sig["val_init"] == "pub fn val_init(i: i32) -> Result<val, i32>"
    assert sig["val_tag"] == "pub fn val_tag(v: &val) -> i32"
    assert sig["val_is_int"] == "pub fn val_is_int(v: Option<&val>) -> bool"
    assert sig["val_set_double"] == "pub fn val_set_double(v: &mut val, d: f64) -> ()"
    assert sig["bag_at"] == "pub fn bag_at(b: &mut bag, i: i32) -> Option<&mut val>"
    assert sig["bag_add"] == "pub fn bag_add(b: &mut bag, v: Box<val>) -> i32"
    assert sig["val_free"] == "pub fn val_free(v: Box<val>) -> ()"
    assert sig["bag_free"] == "pub fn bag_free(b: Box<bag>) -> ()"
    assert by_function["bag_add"].handle_role == "mutator"
    assert by_function["bag_add"].handle_types == ["bag", "val"]
    assert by_function["val_tag"].handle_types == ["val"]


def test_borrower_without_mutator_borrows_shared(tmp_path):
    source = """
#include <stdlib.h>
struct leaf { int x; struct leaf *up; };
struct tree { struct leaf *root; };
struct tree *tree_new(void) { struct tree *t = malloc(sizeof *t); t->root = NULL; return t; }
struct leaf *tree_root(const struct tree *t) { return t->root; }
int leaf_x(const struct leaf *l) { return l->x; }
"""
    sig = {p.function: p.target_signature for p in _plans(tmp_path, source) if p.status == "planned"}
    assert sig["tree_root"] == "pub fn tree_root(t: &tree) -> Option<&leaf>"


def test_non_handle_plans_unchanged(tmp_path):
    from tests.test_unit_engine import C_SOURCE
    from safemap.analysis.dependency_graph import create_translation_units
    from safemap.analysis.handle_types import HandleAnalysis
    from safemap.translation.signature_generator import plan_signature

    analysis = _analyze(tmp_path, C_SOURCE)
    functions = {item.name: item for item in analysis.functions}
    for function in analysis.functions:
        assert plan_signature(function, True, analysis.structs, functions) == plan_signature(
            function, True, analysis.structs, functions,
            handles=HandleAnalysis(),
        )
    plans = _plans(tmp_path / "again", C_SOURCE)
    assert all(p.handle_role == "" and p.handle_types == [] for p in plans)


def test_freeing_a_field_is_a_write(tmp_path):
    source = """
#include <stdlib.h>
struct node { int v; struct node *kid; };
struct node *node_new(int v) { struct node *n = malloc(sizeof *n); n->v = v; n->kid = NULL; return n; }
void node_free(struct node *n) { free(n); }
void node_drop_kid(struct node *n) { node_free(n->kid); }
"""
    h = _handles(tmp_path, source)
    assert h.handle_params["node_drop_kid"] == {"n": "write"}
    assert h.roles["node_drop_kid"] == "mutator"


def test_handle_type_is_never_projected(tmp_path):
    source = """
#include <stdlib.h>
struct val { int tag; struct val *parent; };
struct val *val_new(int t) { struct val *v = malloc(sizeof *v); v->tag = t; v->parent = NULL; return v; }
int val_tag(struct val *v) { return v->tag; }
"""
    plans = {p.function: p for p in _plans(tmp_path, source)}
    assert plans["val_tag"].handle_role == "observer"
    assert plans["val_tag"].target_signature == "pub fn val_tag(v: &val) -> i32"
