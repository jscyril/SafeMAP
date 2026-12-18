# API-Sequence Validation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Plan, translate and differentially test C functions that take or return library-built structs ("handles") by running generated call sequences through the library's own functions, crediting each function separately with removal-based blame.

**Architecture:** A new analysis pass finds handle types and each function's role. The planner maps those roles to safe Rust signatures. The unit engine asks the LLM once per library for the handle type definitions (a "type unit"). A new sequence harness, reusing `unit_harness.py`'s value generation, builders and comparison, generates sequences per handle group and is dispatched from `validate_units`, so the pipeline, feedback check and mutation script pick it up unchanged.

**Tech Stack:** Python 3 (stdlib, existing SafeMAP modules), clang with ASan/UBSan and SanitizerCoverage, cargo, pytest.

**Spec:** `docs/superpowers/specs/2026-12-07-api-sequence-validation-design.md`

## Global Constraints

- Only `engine: unit` is changed; `safe_synthesizer.synthesize_safe_crate` (legacy) is untouched.
- Nothing per library: roles, signatures and sequences are derived from the C AST/body and planned signatures only.
- Units harnessable today keep their current per-function harness and results (all existing tests stay green unchanged).
- Acceptance seed `validation.seed`; feedback seed `validation.seed + 7919`; feedback never sees acceptance sequences.
- Sequence length 2..8; sequences per handle group = `validation.differential_test_inputs`.
- `weakly_validated` below 80% edge coverage, as today.
- Sanitizers: ASan + UBSan, `detect_leaks=0` (already in `_compare`).
- Out of scope, stay refused: constructors doing file I/O (microtar `mtar_open`), returns of pointers to static storage (tiny-regex-c `re_compile`), multi-file C projects.
- Final Rust policy unchanged: `#![forbid(unsafe_code)]`, no raw-pointer public API.

## Review Focus

1. A handle type whose only constructor is refused for another reason: every user of the type must end `untestable_no_constructor`, not `not_harnessable` or a crash. Test in Task 4.
2. A constructor returning NULL on most random inputs (parse of a random string): sequences must print `NULL`, skip on both sides, and the function counts as exercised only through non-NULL sequences. Test in Task 4.
3. A consumer called with a value it rejects (C returns failure and does not take ownership; Rust drops the `Box`): outputs still compare equal and ASan reports no error with leaks off. Test in Task 4.
4. `scripts/harness_mutation_check.py` calling `validate_units` with a single handle unit id: the sequence harness must find the other group functions in the crate and return a verdict for that unit. Test in Task 4.
5. Two handle types in one library (parson `JSON_Value` and `JSON_Object`): one type unit defines both; a borrower from one to the other works inside one step. Test in Task 3 (type unit) and Task 4 (borrower step).

---

### Task 1: Handle-type analysis and fixture library

**Files:**
- Create: `safemap/analysis/handle_types.py`
- Create: `tests/fixtures/handles/lib.c`
- Test: `tests/test_handle_types.py`

**Interfaces:**
- Produces:
  ```python
  @dataclass
  class HandleAnalysis:
      types: set[str]                     # C struct names that are handles
      roles: dict[str, str]               # function -> "constructor" | "initializer" | "observer"
                                          #   | "borrower" | "mutator" | "destructor" | ""
      handle_params: dict[str, dict[str, str]]  # function -> {param: "read" | "write" | "free" | "consume" | "init"}
      borrowed_from: dict[str, str]       # borrower function -> handle parameter it borrows from
  def find_handles(functions: list[FunctionInfo], structs: list[StructInfo]) -> HandleAnalysis
  ```
  A function using a handle in two roles gets the stronger one in this order: destructor > mutator > borrower > observer; constructor/initializer when it produces a handle and takes none.

- [ ] **Step 1: Write the fixture `tests/fixtures/handles/lib.c`**

  One C file, no I/O. It contains:
  - `struct val { int tag; union { int i; double d; } u; struct val *parent; };` (tag 0 = int, 1 = double);
  - `struct bag { int count; struct val *items[2]; };` (capacity 2, so short sequences reach "full")
  - constructors `struct val *val_int(int i)` and `struct val *val_parse(const char *s)` (atoi-based; returns NULL when `s` does not start with a digit or `-`), `struct bag *bag_new(void)` (all `malloc`);
  - initializer `int val_init(struct val *out, int i)` (fills every field, returns 0, or -1 when `i < 0` without writing);
  - observers `int val_tag(const struct val *v)`, `int val_get_int(const struct val *v)` (0 if not int), `int bag_count(const struct bag *b)`;
  - mutator `void val_set_double(struct val *v, double d)` (sets tag 1 and `u.d`);
  - borrower `struct val *bag_at(struct bag *b, int i)` (NULL out of range);
  - consumer `int bag_add(struct bag *b, struct val *v)` (stores `v` into `items[count++]` and returns 0; returns -1 without storing when full);
  - destructors `void val_free(struct val *v)`, `void bag_free(struct bag *b)` (frees items then the bag).

- [ ] **Step 2: Write failing tests in `tests/test_handle_types.py`**

  Analyse the fixture with `analyze_c_project` (same helper shape as `tests/test_unit_engine.py::_plan`). Assertions:
  ```python
  assert h.types == {"val", "bag"}
  assert h.roles["val_int"] == "constructor" and h.roles["bag_new"] == "constructor"
  assert h.roles["val_init"] == "initializer"
  assert h.roles["val_tag"] == "observer" and h.roles["bag_count"] == "observer"
  assert h.roles["val_set_double"] == "mutator"
  assert h.roles["bag_at"] == "borrower" and h.borrowed_from["bag_at"] == "b"
  assert h.handle_params["bag_add"] == {"b": "write", "v": "consume"}
  assert h.roles["val_free"] == "destructor" and h.handle_params["val_free"] == {"v": "free"}
  ```
  Plus `test_struct_without_constructor_is_not_a_handle` (a struct with a pointer field used only as a parameter) and `test_static_storage_return_is_not_a_constructor` (`static struct val pool[4]; struct val *val_pool(int i) { return &pool[i]; }` gives role `""` and `val` not a handle when that is its only producer).

- [ ] **Step 3: Run tests to verify they fail**

  Run: `pytest tests/test_handle_types.py -v`
  Expected: FAIL with `ModuleNotFoundError: safemap.analysis.handle_types`.

- [ ] **Step 4: Implement `find_handles` in `safemap/analysis/handle_types.py`**

  Candidates: structs not in `projectable_struct_names` usage for these functions, i.e. those with pointer, union or function-pointer fields (`signature_generator._field_is_scalar` false for some field). Producers: a function returning `T *` that has the `manual_allocation` idiom or returns the result of a project function that does (fixed point over `calls`); an `initializer` is an output-parameter `T *` (`PointerFact.usage_kind == "output_parameter"`) with a scalar status return. Borrowers: return `T *`/`U *` built from a handle parameter (`return p->field...`, `return p->items[i]`) with exactly one handle parameter. Types reachable from a producer or a borrower's return become handles; iterate to a fixed point. Parameter kinds: `free` when the parameter is passed to `free` or to a project destructor; `consume` when assigned into a field/element of another handle parameter, directly or via a callee with that parameter `consume` (greatest fixed point, as in `pointer_classifier.resolve_callbacks`); `write` per the existing write detection (`pointer_classifier._field_written`); else `read`. Reuse `_strip_literals`, `_enclosing_call`, `_call_args` from `pointer_classifier`.

- [ ] **Step 5: Run tests to verify they pass**

  Run: `pytest tests/test_handle_types.py -v`
  Expected: PASS.

- [ ] **Step 6: Commit**

  ```bash
  git add safemap/analysis/handle_types.py tests/fixtures/handles/lib.c tests/test_handle_types.py
  git commit -m "v3: find library-built handle types and function roles"
  ```

### Task 2: Planner rows for handles

**Files:**
- Modify: `safemap/models.py` (`MigrationPlan`, after `internal_calls`)
- Modify: `safemap/translation/signature_generator.py` (`plan_signature`, `_return_type`)
- Modify: `safemap/translation/migration_planner.py:35-130`
- Test: `tests/test_handle_types.py`

**Interfaces:**
- Consumes: `find_handles`, `HandleAnalysis` (Task 1).
- Produces:
  - `MigrationPlan.handle_role: str = ""` and `MigrationPlan.handle_types: list[str] = field(default_factory=list)`.
  - `plan_signature(function, use_safe_signatures=True, structs=None, functions=None, handles: HandleAnalysis | None = None) -> tuple[str, list[str]]`.
  - `create_migration_plans` calls `find_handles(analysis.functions, analysis.structs)` once and passes it; it fills `handle_role` / `handle_types` on every plan.

- [ ] **Step 1: Write failing planner tests** (`test_planner_rows_for_handles`), on the fixture:

  ```python
  sig = {p.function: p.target_signature for p in plans if p.status == "planned"}
  assert sig["val_int"] == "pub fn val_int(i: i32) -> Option<Box<val>>"
  assert sig["val_init"] == "pub fn val_init(i: i32) -> Result<val, i32>"
  assert sig["val_tag"] == "pub fn val_tag(v: &val) -> i32"
  assert sig["val_set_double"] == "pub fn val_set_double(v: &mut val, d: f64)"
  assert sig["bag_at"] == "pub fn bag_at(b: &mut bag, i: i32) -> Option<&mut val>"
  assert sig["bag_add"] == "pub fn bag_add(b: &mut bag, v: Box<val>) -> i32"
  assert sig["val_free"] == "pub fn val_free(v: Box<val>)"
  assert by_function["bag_add"].handle_role == "mutator"
  assert by_function["bag_add"].handle_types == ["bag", "val"]
  ```
  Nullable-tested handle parameters plan `Option<&val>` (add one fixture function `int val_is_int(const struct val *v) { return v && v->tag == 0; }` → `pub fn val_is_int(v: Option<&val>) -> bool`). And `test_non_handle_plans_unchanged`: every non-handle plan in the existing fixture of `tests/test_unit_engine.py` has the same signature as before (run with and without `handles`).

- [ ] **Step 2: Run to verify failure**

  Run: `pytest tests/test_handle_types.py -k planner -v`
  Expected: FAIL (handle units currently `rejected` with "No safe type mapping").

- [ ] **Step 3: Implement the table rows from spec section 1 in `plan_signature` / `_return_type`**, keyed by `handles.handle_params[function.name][parameter]` and `handles.roles`. A borrower takes `&mut T` and returns `Option<&mut U>` when the library has any mutator of `U` (so a borrow can be mutated within a step), else `&T` / `Option<&U>`. An initializer's output parameter is dropped from the Rust parameters (like a moved output). A handle unit refused for another reason still reports that issue.

- [ ] **Step 4: Run the planner tests and the whole suite**

  Run: `pytest tests/test_handle_types.py tests/test_unit_engine.py tests/test_migration_planner.py tests/test_signature_generator.py -q`
  Expected: all pass.

- [ ] **Step 5: Commit**

  ```bash
  git add safemap/models.py safemap/translation/signature_generator.py safemap/translation/migration_planner.py tests/test_handle_types.py tests/fixtures/handles/lib.c
  git commit -m "v3: plan safe signatures for handle constructors, users and destructors"
  ```

### Task 3: Type unit and synthesis order

**Files:**
- Modify: `safemap/translation/unit_synthesis.py` (`synthesize_units`, new helpers next to `build_synthesis_prompt`)
- Test: `tests/test_sequence_harness.py` (new; synthesis-only tests here)

**Interfaces:**
- Consumes: `MigrationPlan.handle_role`, `handle_types` (Task 2).
- Produces:
  - `TYPE_UNIT_MARKER = "SAFEMAP TYPE UNIT"` (first line of the prompt; `StaticLLMClient` keys on it in tests).
  - `build_type_unit_prompt(structs: list[StructInfo], plans: list[MigrationPlan], c_context: str) -> str`: the C definitions of every handle struct, the planned signatures of every handle plan, and the policy (`forbid(unsafe_code)`, no raw pointers, type names equal the C struct names, `pub` fields not required).
  - `order_plans(plans: list[MigrationPlan]) -> list[MigrationPlan]`: non-handle plans in their existing order first, then handle plans by role: constructor, initializer, observer, borrower, mutator, destructor (stable within a role).
  - `UnitOutcome.status == "type_unit_failed"` for every handle plan when the type unit is not admitted. The admitted type unit is written to `synthesis/type_unit.json` (`{"status", "rust_code", "reason"}`) and appended to the prelude.

- [ ] **Step 1: Write failing tests**

  `test_type_unit_is_admitted_and_used`: `StaticLLMClient({TYPE_UNIT_MARKER: TYPES, "struct val *val_int": VAL_INT, ...})` where `TYPES` defines `pub enum ValKind { Int(i32), Double(f64) }`, `pub struct val { pub kind: ValKind }`, `pub struct bag { pub items: Vec<Box<val>> }`; assert `synthesis/type_unit.json` status `"admitted"` and `val_int` outcome `compiled`.
  `test_failed_type_unit_blocks_only_handle_units`: `TYPES` containing `unsafe {}`; assert every handle plan `type_unit_failed` and a non-handle function in the same file still `compiled`.
  `test_handle_plans_are_ordered_by_role`: `order_plans` on the fixture plans gives constructors before `val_tag` before `val_set_double` before `val_free`.

- [ ] **Step 2: Run to verify failure**

  Run: `pytest tests/test_sequence_harness.py -k "type_unit or ordered" -v`
  Expected: FAIL (`ImportError: TYPE_UNIT_MARKER`).

- [ ] **Step 3: Implement**: in `synthesize_units`, iterate `order_plans(planned)`; before the first handle plan, if a client is given, request the type unit once and admit it with the same `cargo check` path as `_admit` (signature check skipped); with no client, handle plans get `type_unit_failed`. Deterministic rules are not tried for handle plans.

- [ ] **Step 4: Run tests**

  Run: `pytest tests/test_sequence_harness.py tests/test_unit_engine.py -q`
  Expected: all pass.

- [ ] **Step 5: Commit**

  ```bash
  git add safemap/translation/unit_synthesis.py tests/test_sequence_harness.py
  git commit -m "v3: one LLM type unit per library for handle types; order handle plans by role"
  ```

### Task 4: Sequence harness with removal blame

**Files:**
- Create: `safemap/validation/sequence_harness.py`
- Modify: `safemap/validation/unit_harness.py` (`UnitBehavior` fields; `validate_units` dispatch)
- Test: `tests/test_sequence_harness.py`

**Interfaces:**
- Consumes: plans with `handle_role` / `handle_types`; `unit_harness` helpers `_slot_for`, `_case_values`-style scalar/string generation (`_scalar_value`, `_string_value`, `_mined_constants`), `_build_c`/`_build_rust` patterns, `_parse_lines`, `run_command`, sanitizer env and `MIN_DEFINED_FRACTION` from `_compare`, coverage `guide`.
- Produces:
  - `UnitBehavior.harness: str = "function"` (`"sequence"` for handle units), `UnitBehavior.sequences: int = 0`, `UnitBehavior.no_observable_output: bool = False`.
  - New statuses: `untestable_no_constructor`, `untestable_no_observer`.
  - `@dataclass Call: function: str; args: list; target: int | None` (handle variable index or None); `@dataclass Sequence: calls: list[Call]`.
  - `generate_sequences(group: list[MigrationPlan], functions: dict[str, FunctionInfo], rng: random.Random, count: int) -> list[Sequence]`.
  - `validate_sequences(c_source: Path, rust_root: Path, work: Path, functions, plans, structs, unit_ids: list[str], *, cases: int, seed: int, include_dirs=None, guided=True) -> dict[str, UnitBehavior]`.
  - `blame(sequence: Sequence, c_out: list[str], rust_variants: dict[int, bool]) -> set[str]` where `rust_variants[k]` says whether the sequence with call `k` removed matched C.
  - `validate_units` sends unit ids whose plan has a `handle_role` to `validate_sequences` and the rest to the existing path; it returns the merged dict.

- [ ] **Step 1: Write failing tests** in `tests/test_sequence_harness.py`, each building the fixture crate through `synthesize_units` with a `StaticLLMClient` (correct translations `VAL_INT`, `VAL_TAG`, ... as module constants), then calling `validate_units(..., cases=150, seed=3)`:

  - `test_correct_handle_library_is_accepted`: every handle unit `status == "passed"`, `harness == "sequence"`, `sequences > 0`; `val_free` and `bag_free` have `no_observable_output is True`.
  - `test_wrong_getter_blames_only_the_getter`: `val_get_int` returns `0` always → `val_get_int` `failed`; `val_int`, `val_tag`, `val_set_double` `passed`.
  - `test_missing_write_blames_only_the_setter`: `val_set_double` leaves the tag → only `val_set_double` `failed`.
  - `test_wrong_constructor_blames_its_sequences`: `val_int` stores `i + 1` → `val_int` and every function that only ran in sequences with it `failed`.
  - `test_consumer_moves_ownership`: among the generated sequences at least one calls `bag_add` on a full bag (third add); `bag_add` is `passed` and no case is reported undefined (Review Focus 3).
  - `test_initializer_is_a_constructor`: `val_init` with negative `i` gives `Err(-1)` on both sides; status `passed`.
  - `test_null_constructor_results_are_skipped`: `val_parse` on random strings; outputs contain `NULL` lines and the unit still `passed` (Review Focus 2).
  - `test_refused_constructor_makes_users_untestable`: plans for `val_int`, `val_parse`, `val_init` marked `rejected` → `val_tag` `untestable_no_constructor` (Review Focus 1).
  - `test_single_unit_validation_finds_group_in_crate`: `validate_units(..., unit_ids=[val_tag_unit])` returns a verdict for that unit only, status `passed` (Review Focus 4).
  - `test_borrowed_handle_mutated_within_step`: a sequence using `bag_at` then `val_set_double` on the borrow compiles in Rust and matches (Review Focus 5).

- [ ] **Step 2: Run to verify failure**

  Run: `pytest tests/test_sequence_harness.py -v`
  Expected: FAIL (`ModuleNotFoundError: safemap.validation.sequence_harness`).

- [ ] **Step 3: Implement `generate_sequences`**

  Seeded by `random.Random(f"{seed}:seq:{group_key}")`. Step 1: one or two producer calls (constructor or initializer) with arguments from the existing scalar/string generators and mined constants. Step 2: random mutator/observer/borrower/consumer calls on live handles until length is reached (2..8); a consumer's moved argument comes from a fresh producer call inside the same step and is marked consumed. A borrower opens a step: 1–3 further calls on the borrow, then it is dropped. Step 3: every observer on each live handle, then its destructor. After every mutator and producer at least one observer call on that handle follows. Functions available = planned group functions whose `pub fn` appears in the crate's `src/lib.rs`.

- [ ] **Step 4: Implement rendering and running** in `sequence_harness.py`: one harness spec per sequence (case index = sequence index), C and Rust programs in the same layout as `_build_c`/`_build_rust` (positional dispatch, `sm_unit_{i}`), each case printing one line made of `function=output` fields joined by `\x1f`; a `None`/NULL handle prints `function=NULL` and later calls on it print `function=SKIP` on both sides. Comparison and C-undefined exclusion exactly as `_compare`.

- [ ] **Step 5: Implement blame and verdicts** (spec "Decided", b2): for each mismatching sequence, build its removal variants (one per non-producer call; drop the calls that depend on a removed borrower step) and run them as a second spec batch with the same seed. `blame` returns the single removed call whose variant matched; if none or more than one matched, every function in the sequence. Per function: `passed` iff exercised in at least one compared sequence and never blamed; `untestable_no_constructor` when no producer of its type is available; `untestable_no_observer` when its type has no available observer; destructors `passed` with `no_observable_output=True` if every sequence they ran in matched and nothing panicked. Edge coverage per function as today; coverage-guided `guide` mutates producer arguments of kept sequences.

- [ ] **Step 6: Wire `validate_units` dispatch and new `UnitBehavior` fields** in `unit_harness.py`.

- [ ] **Step 7: Run tests**

  Run: `pytest tests/test_sequence_harness.py tests/test_unit_engine.py tests/test_harness_generator.py tests/test_coverage_guided.py -q`
  Expected: all pass.

- [ ] **Step 8: Commit**

  ```bash
  git add safemap/validation/sequence_harness.py safemap/validation/unit_harness.py tests/test_sequence_harness.py
  git commit -m "v3: sequence harness for handle units with removal-based blame"
  ```

### Task 5: Pipeline feedback, metrics and reports

**Files:**
- Modify: `safemap/pipeline.py` (`_feedback_check`, `_score_unit_crate` around lines 600-660)
- Modify: `safemap/models.py` (`RunMetrics`)
- Modify: `safemap/benchmarks/benchmark_runner.py` (Mode Summary / Validation Statuses tables)
- Modify: `research/V3_CHANGES.md` (new section)
- Test: `tests/test_pipeline.py`, `tests/test_benchmark_runner.py`

**Interfaces:**
- Consumes: `validate_units` dispatch and `UnitBehavior.harness` / `no_observable_output` (Task 4); `type_unit_failed` (Task 3).
- Produces: `RunMetrics.sequence_validated_unit_ids: list[str]`, `RunMetrics.no_observable_output_unit_ids: list[str]`; report column "Accepted via sequences" in Mode Summary; statuses `type_unit_failed`, `untestable_no_constructor`, `untestable_no_observer` counted in Validation Statuses and failure categories.

- [ ] **Step 1: Write failing tests**

  `tests/test_pipeline.py::test_handle_units_scored_through_sequences`: run the unit-engine pipeline on the fixture with a `StaticLLMClient`; assert accepted handle units appear in `fully_safe_accepted_unit_ids` and in `sequence_validated_unit_ids`, `val_free` in `no_observable_output_unit_ids`, and that feedback calls used seed `seed + 7919` (record via the store path `validation/feedback/<unit>`).
  `tests/test_benchmark_runner.py::test_mode_summary_reports_sequence_acceptances`: a metrics row with two sequence-validated ids renders `2` in the new column.

- [ ] **Step 2: Run to verify failure**

  Run: `pytest tests/test_pipeline.py -k handle tests/test_benchmark_runner.py -k sequence -v`
  Expected: FAIL.

- [ ] **Step 3: Implement**: `_feedback_check` needs no new call path (dispatch is in `validate_units`), only the plan list it passes must include the group's plans so sequences can find them. Fill the new metric lists in `_score_unit_crate` from `UnitBehavior.harness` and `no_observable_output`; add the column and statuses in `benchmark_runner.py`. Add a V3_CHANGES section describing the mode, the b2 rule, the exercised rule and the out-of-scope cases (copy from the spec).

- [ ] **Step 4: Run the full suite**

  Run: `pytest -q`
  Expected: all pass (previous count 144+ plus the new tests).

- [ ] **Step 5: Run on the development corpus and record the result**

  Run: `python -m safemap.cli final-eval --benchmarks external_corpus/conference_heldout/projects --config research/v3_development_claude_code.yaml --mode safemap_guided --output SafeMAP_versions/v3/raw_runs/seq_run1` (the input path is `project.input` of that config; outputs go under `SafeMAP_versions/v3/raw_runs`, never `/tmp`)
  Expected: completes; parson/json-parser handle units appear with `harness: "sequence"`. Record accepted counts per library in V3_CHANGES next to cc_run1 (79 / 353).

- [ ] **Step 6: Commit**

  ```bash
  git add safemap/pipeline.py safemap/models.py safemap/benchmarks/benchmark_runner.py research/V3_CHANGES.md tests/test_pipeline.py tests/test_benchmark_runner.py
  git commit -m "v3: score and report handle units validated through sequences"
  ```
