# Recursive Groups and Internal Helpers Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let the unit engine translate a recursive group as one unit and carry refused internal helpers inside their callers, so parson's destructor, insertion and parser groups and its array/object constructors stop blocking 64 units.

**Architecture:** The planner gives a multi-function unit one `MemberPlan` per function and lists, per unit, the refused `static` callees it must define privately. Synthesis sends one prompt per unit (members + helpers) and admits the response only if every planned member has its exact signature. Validation expands a group into per-member pseudo-plans (`<unit>#<function>`), runs the existing per-function and sequence harnesses on them, and merges the verdicts: the group passes only if every member passes.

**Tech Stack:** Python 3, libclang (`clang.cindex`), cargo, pytest.

**Spec:** `docs/superpowers/specs/2026-12-19-recursive-groups-and-helpers-design.md`

## Global Constraints

- On only in v3: new flag `translation.unit_bundles: bool = False`, set `true` in every `research/v3_*.yaml`; with it off, plans, prompts and outcomes are byte-identical to today.
- A single-function unit with no bundled helper keeps today's prompt and admission exactly (the response cache depends on identical prompts).
- A bundled helper is never counted as accepted; the headline metric (fully safe accepted units) is unchanged. A group counts as one unit, accepted iff every planned member is accepted.
- Bundling never bypasses a safety refusal: mutable global state, `unsafe_required`, unsupported constructs, callbacks, file I/O.
- Only `static` (internal linkage) functions are bundled.

## Rulings carried in from the spec

- The spec's clause "a planned helper is tried on its own first and becomes bundleable if it ends untestable" is dropped: the dependency gate counts a callee as available once it *compiles* (`accepted` in `synthesize_units` holds compiled code), so a planned helper that compiles never blocks its callers, and one that fails to compile is a model failure, which the spec excludes from bundling. Only helpers refused at planning are bundled. Cost if wrong: none found; parson's parser is covered by the group rule (it compiles as a group and its callers proceed).

## Review Focus

- A helper with several callers (parson `json_value_get_string_desc`, 4 callers): defined once, by the first accepted caller; a later caller must not redefine it (duplicate `fn` → compile error). Test in Task 2.
- A first caller that fails after defining the helper: its code is dropped, so the next caller must define the helper itself. Test in Task 2.
- A group member whose name equals a Rust keyword or that is renamed by `rust_identifier`: signatures are compared after `_normalize`. Covered by reusing `_normalize`.
- A group whose members span roles (constructor + observer): the group synthesizes at its latest role in `ROLE_ORDER`, after the type unit. Test in Task 1.
- A bundled helper that itself calls a safety-refused function: the helper is not bundleable and the caller stays `dependency_missing`. Test in Task 1.

---

### Task 1: Plan recursive groups and bundled helpers

**Files:**
- Modify: `safemap/models.py` (`FunctionInfo.is_static`, `MemberPlan`, `MigrationPlan.members`, `MigrationPlan.bundled_helpers`)
- Modify: `safemap/analysis/c_analyzer.py` (set `is_static`)
- Modify: `safemap/translation/migration_planner.py`
- Modify: `safemap/config.py`, `safemap/pipeline.py` (pass the flag at the main plan call and in `_direct_contract`), `research/v3_*.yaml`
- Create: `tests/fixtures/bundles/lib.c`, `tests/test_unit_bundles.py`

**Interfaces:**
- Produces:
  - `FunctionInfo.is_static: bool = False` — libclang: `cursor.linkage == LinkageKind.INTERNAL`; regex fallback: the definition text starts with `static`.
  - `@dataclass class MemberPlan(JsonModel)`: `function: str`, `target_signature: str`, `status: str` (`"planned"` or `"helper"`), `handle_role: str = ""`, `handle_types: list[str] = []`, `signature_issues: list[str] = []`, `reason: str | None = None`.
  - `MigrationPlan.members: list[MemberPlan] = []` (empty for a single-function unit) and `MigrationPlan.bundled_helpers: list[str] = []` (C names, sorted, transitive).
  - `create_migration_plans(..., use_bundles: bool = False)`.
  - `bundleable(plan: MigrationPlan, function: FunctionInfo) -> bool` in `migration_planner.py`.
  - `TranslationConfig.unit_bundles: bool = False`.

Rules the code must implement:
- `bundleable`: `function.is_static`, plan status not `"planned"`, and its refusal is a signature one: eligibility reasons exactly one of `"Pointer role, ownership, or aliasing could not be resolved statically"`, `"Multiple mutable pointer-like parameters create unresolved aliasing risk"`, or eligible with `signature_issues`; no pointer fact of usage `callback`/`callback_context`; not file I/O (reuse `handle_types.FILE_IO` transitively, as `find_handles` does).
- A group (unit with >1 member), when `use_bundles`: plan each member with the existing single-function logic (extract it as `_plan_function(function, unit, ...) -> MigrationPlan`). Member status `"planned"` if its own plan is planned, `"helper"` if not planned but `bundleable`; any other member → the group is refused with that member's reason. Group `status` `"planned"` iff at least one member is planned. Group `function` stays `unit.c_function`; `target_signature` = first planned member's; `handle_role` = the member role latest in `unit_synthesis.ROLE_ORDER`; `handle_types` = union; `internal_calls` = union of members' calls minus the members.
- `bundled_helpers` for every planned unit: closure over `internal_calls` of refused, `bundleable` callees; a helper whose own callee is refused and not bundleable makes the helper not bundleable (it stays a missing dependency).
- With `use_handles`, a function with a handle role that is eligible is planned even with no idiom pattern.

- [ ] **Step 1: Write the fixture `tests/fixtures/bundles/lib.c`**

Contents (exact names; bodies are the builder's):
`struct node { int value; struct node *parent; struct node *child; };`,
`int is_even(int n)` / `int is_odd(int n)` (mutually recursive, `n <= 0` base case),
`struct node *node_new(int v)` (malloc constructor, NULL on malloc failure),
`static struct node *node_make(struct node *parent, int v)` (allocates, sets `parent`),
`int node_add_child(struct node *n, int v)` (calls `node_make(n, v)`, stores it in `n->child` if empty, returns 0, else -1),
`int node_value(const struct node *n)`, `int node_depth(const struct node *n)` (counts `child` links),
`void node_free(struct node *n)` and `static void node_free_children(struct node *n)` (mutually recursive),
`static int counter;` `static int bump(void)` (writes `counter`), `int next_id(void)` (returns `bump()`).

- [ ] **Step 2: Write the failing tests in `tests/test_unit_bundles.py`**

```python
def test_groups_are_off_by_default(tmp_path):
    plans = _plans(tmp_path, use_bundles=False)
    assert all(not p.members and not p.bundled_helpers for p in plans.values())

def test_recursive_pair_is_one_planned_unit(tmp_path):
    plan = _plans(tmp_path)["is_even"]          # keyed by every member name
    assert plan.status == "planned"
    assert [(m.function, m.status) for m in plan.members] == [("is_even", "planned"), ("is_odd", "planned")]
    assert "is_odd" not in plan.internal_calls

def test_destructor_group_keeps_static_member_as_helper(tmp_path):
    plan = _plans(tmp_path)["node_free"]
    assert plan.handle_role == "destructor"
    assert {m.function: m.status for m in plan.members}["node_free"] == "planned"

def test_refused_static_helper_is_bundled_into_its_caller(tmp_path):
    plans = _plans(tmp_path)
    assert plans["node_make"].status != "planned"
    assert plans["node_add_child"].bundled_helpers == ["node_make"]

def test_global_state_helper_is_not_bundled(tmp_path):
    plans = _plans(tmp_path)
    assert plans["next_id"].bundled_helpers == []
    assert "bump" in plans["next_id"].internal_calls

def test_static_is_detected(tmp_path):
    functions = _analysis(tmp_path).functions
    assert {f.name for f in functions if f.is_static} == {"node_make", "node_free_children", "bump"}

def test_handle_function_without_patterns_is_planned(tmp_path):
    assert _plans(tmp_path)["node_free"].status == "planned"
```

`_plans(tmp_path, use_bundles=True)` copies the fixture project, analyzes it and returns `{member or function name: plan}` from `create_migration_plans(..., use_handles=True, use_bundles=use_bundles)` (as `tests/test_handle_types.py` does).

- [ ] **Step 3: Run them**

Run: `python -m pytest tests/test_unit_bundles.py -q`
Expected: FAIL (`is_static` / `members` / `use_bundles` do not exist)

- [ ] **Step 4: Implement the Interfaces above**, then the flag: `TranslationConfig.unit_bundles`, `unit_bundles: true` in every `research/v3_*.yaml` (next to `handle_sequences`), and `use_bundles=config.translation.unit_bundles` in `pipeline.py` (main plan call, `_direct_contract`).

If the analysis of the fixture disagrees with a test's premise (e.g. `node_make` is planned), change the fixture, not the rule, and ledger it.

- [ ] **Step 5: Run the task's tests and the planner suites**

Run: `python -m pytest tests/test_unit_bundles.py tests/test_handle_types.py tests/test_config.py -q`
Expected: PASS

- [ ] **Step 6: Commit** — `v3: plan recursive groups as one unit and bundle refused static helpers`

### Task 2: Synthesize groups and helpers in one response

**Files:**
- Modify: `safemap/translation/unit_synthesis.py`
- Modify: `safemap/llm/response_parser.py` (multi-item parse)
- Test: `tests/test_unit_bundles.py`

**Interfaces:**
- Consumes: `MigrationPlan.members`, `MigrationPlan.bundled_helpers` (Task 1).
- Produces:
  - `parse_unit_response(text: str, public: list[str], private: list[str]) -> str` in `response_parser.py`: the fenced or bare Rust holding every named item; raises `ValueError` naming a missing function; runs `reject_forbidden_constructs`.
  - In `synthesize_units`: `provided: dict[str, str]` (C name → Rust signature) replaces `call not in accepted` in the dependency gate and the callee list of `build_synthesis_prompt`; `accepted` stays keyed by the unit's `plan.function` and holds the unit's whole code.
  - `_admit(...)` for a unit with members or helpers: every planned member's `pub fn` signature matches its `MemberPlan.target_signature` under `_normalize`; each helper is defined without `pub`; then the existing `cargo check`.

Rules:
- A unit is "bundle-shaped" if it has members or `bundled_helpers - provided` is non-empty; only then is the new prompt and parser used. Otherwise everything stays as today.
- Bundle prompt: the existing template with `<<<C_FUNCTION>>>` holding every planned member's C body, then the helpers' C bodies; the required signatures listed one per line; the sentence "Also write these C helpers as private Rust functions (`fn`, not `pub fn`), with safe signatures of your choice: <names>".
- After a bundle unit compiles, add its members and the helpers it defined to `provided` (signatures from the code). A later unit needing the same helper sees it in `<<<RUST_CALLEES>>>` and must not redefine it.
- Repair and behaviour-retry prompts reuse the bundle prompt.

- [ ] **Step 1: Write the failing tests**

```python
def test_group_response_defines_both_members(tmp_path):
    outcomes = _synthesize(tmp_path, {"int is_even(": IS_EVEN_AND_ODD})   # one response, both fns
    assert outcomes["is_even"].status == "compiled"

def test_group_missing_a_member_is_refused(tmp_path):
    outcomes = _synthesize(tmp_path, {"int is_even(": IS_EVEN_ONLY})
    assert outcomes["is_even"].status in {"compile_failed", "rejected_policy"}
    assert "is_odd" in outcomes["is_even"].reason

def test_helper_is_private_and_defined_once(tmp_path):
    outcomes, crate = _synthesize(tmp_path, {..., "int node_add_child(": ADD_CHILD_WITH_HELPER,
                                             "int node_depth(": DEPTH}, crate=True)
    source = (crate / "src/lib.rs").read_text()
    assert source.count("fn node_make(") == 1 and "pub fn node_make" not in source

def test_public_helper_is_rejected(tmp_path):
    outcomes = _synthesize(tmp_path, {..., "int node_add_child(": ADD_CHILD_WITH_PUB_HELPER})
    assert outcomes["node_add_child"].status != "compiled"

def test_next_caller_defines_helper_when_first_failed(tmp_path): ...
    # first caller's response fails to compile; second caller's prompt asks for node_make

def test_single_function_prompt_is_unchanged(tmp_path):
    # with unit_bundles on, a unit with no members/helpers gets byte-identical prompt to unit_bundles off
```

Fill the `...` with the fixture's correct translations (as `tests/test_sequence_harness.py` does with `CORRECT`). For the last two, add a second caller of `node_make` to the fixture (`int node_add_sibling(struct node *n, int v)`) in this step.

- [ ] **Step 2: Run** `python -m pytest tests/test_unit_bundles.py -q` — Expected: the six new tests FAIL.
- [ ] **Step 3: Implement** the Interfaces and Rules above.
- [ ] **Step 4: Run** `python -m pytest tests/test_unit_bundles.py tests/test_unit_engine.py tests/test_sequence_harness.py -q` — Expected: PASS
- [ ] **Step 5: Commit** — `v3: synthesize recursive groups and bundled helpers in one response`

### Task 3: Validate group members and report bundles

**Files:**
- Create: `safemap/validation/members.py`
- Modify: `safemap/pipeline.py` (`_feedback_check`, `_score_unit_crate`, `_direct_unit_acceptance`), `safemap/models.py` (`RunMetrics.bundled_unit_ids`, `RunMetrics.recursive_group_unit_ids`), `safemap/translation/unit_synthesis.py` (`behavior_feedback` names the member)
- Test: `tests/test_unit_bundles.py`, `tests/test_pipeline.py`

**Interfaces:**
- Consumes: Tasks 1-2.
- Produces:
  - `expand_members(plans: list[MigrationPlan]) -> list[MigrationPlan]`: every plan without members unchanged; a group replaced by one plan per *planned* member, `unit_id=f"{unit}#{member}"`, `function`, `target_signature`, `handle_role`, `handle_types` from the member, other fields copied.
  - `merge_members(unit_id: str, results: dict[str, UnitBehavior]) -> UnitBehavior | None`: over `results` keys `unit_id#*`; `"passed"` iff all passed (sum the case counts, `harness="sequence"` if any member used it, `no_observable_output` only if all did); else the first non-passed member's verdict with `unit_id` set to the group, `reason` prefixed `"<member>: "`, its `first_mismatch` kept.
  - `RunMetrics.bundled_unit_ids: list[str]`, `RunMetrics.recursive_group_unit_ids: list[str]`; unit outcome status `"bundled"` for a refused helper carried by an accepted unit.

Rules:
- `validate_units` is called with `expand_members(plans)` and the member ids of the units being checked; results for groups are merged back with `merge_members` before acceptance. `_feedback_check` does the same for one unit (all plans for handle units, as now).
- `_direct_unit_acceptance`: a group's members must each be found with their planned signature; the group is checked through the expanded plans and merged.
- `UNIT_FAILURE_CATEGORY` needs no entry for `bundled` (it is not a failure: skip it in `_count_unit_failures` like `accepted`).

- [ ] **Step 1: Write the failing tests**

```python
def test_merge_passes_only_when_all_members_pass():
    ok = UnitBehavior("u#a", "a", "passed", "", defined_cases=3, matched=3)
    bad = UnitBehavior("u#b", "b", "failed", "differs", defined_cases=3, mismatched=1, first_mismatch={"inputs": {}, "c": "1", "rust": "2"})
    assert merge_members("u", {"u#a": ok, "u#a2": ok}).status == "passed"   # ids under u#
    merged = merge_members("u", {"u#a": ok, "u#b": bad})
    assert merged.status == "failed" and merged.reason.startswith("b: ") and merged.unit_id == "u"

def test_expand_members_keeps_single_units_and_splits_groups(tmp_path): ...

def test_bundles_end_to_end(tmp_path):   # tests/test_pipeline.py, unit engine, StaticLLMClient
    metrics = ...  # handle_sequences + unit_bundles on, fixture of Task 1, correct responses
    assert unit_of["is_even"] in metrics["recursive_group_unit_ids"]
    assert unit_of["node_free"] in metrics["fully_safe_accepted_unit_ids"]
    assert metrics["unit_outcomes"][unit_of["node_make"]] == "bundled"
    assert unit_of["node_make"] in metrics["bundled_unit_ids"]
    assert unit_of["node_make"] not in metrics["fully_safe_accepted_unit_ids"]
```

- [ ] **Step 2: Run** `python -m pytest tests/test_unit_bundles.py tests/test_pipeline.py -q -k "merge or expand or bundles"` — Expected: FAIL
- [ ] **Step 3: Implement** the Interfaces and Rules.
- [ ] **Step 4: Run** `python -m pytest -q` — Expected: exit 0 (full suite)
- [ ] **Step 5: Commit** — `v3: validate recursive-group members and report bundled helpers`

### Task 4: Development run and write-up

**Files:**
- Modify: `research/V3_CHANGES.md` (section "Recursive groups and internal helpers (2026-12-19)": rules, the dropped-clause ruling, results)
- Create (outside the repo): `../SafeMAP_versions/v3/raw_runs/bundle_run1.sh`, input folder `../SafeMAP_versions/v3/bundle_input/` with copies of `parson`, `tinyexpr` (from `external_corpus/resubmission_heldout/projects`), `printf`, `tiny-regex-c` (from `external_corpus/resubmission_heldout_ext/projects` or wherever they are; check)

- [ ] **Step 1: Planner dry run** — with the planning script pattern from seq_run1, print per library: groups planned, bundled helpers, planned units before/after. Expected: parson's three groups planned (destructors, insertion, parser) and `json_array_make`, `json_object_make` bundled; `json_serialize_to_buffer_r` not bundled.
- [ ] **Step 2: Run** the four libraries, `safemap_guided`, `research/v3_development_claude_code.yaml`, with `SAFEMAP_LLM_CACHE=../SafeMAP_versions/v3/raw_runs/bundle_run1_llm_cache`, `CARGO_BUILD_JOBS=2`, memory logging, through `run_until_done.sh`, output `../SafeMAP_versions/v3/raw_runs/bundle_run1/results.csv`.
Expected: completes; per-library accepted counts recorded.
- [ ] **Step 3: Write up** results (accepted per library vs seq_run1 / cc_run1, groups accepted, bundled helpers, what still limits parson) in `research/V3_CHANGES.md`.
- [ ] **Step 4: Commit** — `v3: recursive groups and helpers: development run`
