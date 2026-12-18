# API-sequence validation for library-built structs

Date: 2026-12-07. Status: approved 2026-12-18. Lands before the v3
implementation freeze (`research/implementation_freeze_v3.json` does not
exist yet), so it is part of v3 and is frozen with it.

## Why

On the v3 development run with Claude Code (79 / 353 accepted), 49 of the 68
units not accepted in the first six libraries never reached the model. The
front end refused them, not the translation. The largest group of refusals
cannot be fixed by a new typing rule alone: the units take or return structs
that are only valid when the library builds them (parson's `JSON_Value` tree
with a tagged union and hash table, its `JSON_Object` / `JSON_Array`, and
json-parser's `json_value`). The
per-function harness (`safemap/validation/unit_harness.py`) builds every
argument field by field, so it cannot test these units, and `_spec` /
`_return_issue` refuse them. `research/V3_CHANGES.md` ("Not attempted") says
the same: they need translation tested through the public API.

This adds a second harness mode, call sequences through the library's own
functions, so these units can be translated, tested against C and accepted.

## Goals

- Units whose struct arguments or returns are library-built ("handles")
  are planned, translated and differentially tested against C.
- The headline metric stays "fully safe accepted units", comparable with
  v1–v3 (decided: option (b) below).
- Every existing acceptance guarantee also holds for sequences: acceptance
  inputs unseen by feedback (seed + 7919), C undefined behaviour excluded via
  ASan/UBSan, edge coverage reported, mutation check applicable.

## Non-goals

- Choosing good Rust data structures for the handle types by static analysis
  (urcrat tag analysis, CROWN/&inator ownership). That is step 3; here the
  LLM chooses, the harness only tests.
- The legacy engine. Only `engine: unit` gets this.
- Multi-file C projects (the unit harness already requires one C file).
- Hand-written tests per library.

## Anti-goals (a failure even if it works)

- Any input, sequence or spec written or tuned per library. Sequences are
  generated from the planned signatures only, so held-out libraries are
  treated exactly like development ones.
- A function accepted without ever being exercised against C, or accepted
  from a sequence that disagreed with C.
- Changing what existing per-function units accept: units that are
  harnessable today keep their current harness and results.

## Decided

- **Credit (user's choice, option b2):** each function is credited
  separately, with blame found by removal. When a sequence mismatches, it is
  rerun once per non-constructor call with only that call removed (the
  variants are extra cases in the same harness binaries, same seed). A call
  whose removal makes the remaining outputs match C is blamed; the other
  functions in that sequence are cleared for it, because their own outputs
  were compared and matched. If no single removal makes it match (including
  when the constructor is the cause), every function in the sequence is
  blamed. A function is accepted iff it is *exercised* (below) in at least
  one compared sequence and is never blamed. A function whose sequences
  cannot run (no constructor of its handle type was accepted) gets
  `untestable_no_constructor`.
- **Exercised (builder check, my call):** a call is exercised in a sequence
  only if some later printed output depends on it: its own return value or
  scalar outputs, or an observer called afterwards on a handle it took,
  returned or mutated. The generator guarantees an observer after every
  mutator and constructor. Destructors produce no output: one is accepted if
  it is called in compared sequences that all matched and never panicked,
  and is reported on its own line, "accepted, no observable output".
  A function with no observer for its type gets `untestable_no_observer`.
- **Approach A:** sequences are a new spec kind inside the existing
  `unit_harness.py`, reusing its value generation, C/Rust builders,
  comparison, sanitizers, coverage and seeds.
- Sequences are generated automatically from planned signatures; no
  per-library specs.

## Approaches considered

- **A. Sequences inside the existing harness (picked).** Reuses everything
  the acceptance check already defends. Cost: `unit_harness.py` grows.
- **B. Separate module on SACTOR's JSON spec.** More general, but duplicates
  slots, generation and comparison, and needs a spec per library (held-out
  ones too). Its ideas (ownership and "who frees" annotations, tag to
  variant) are borrowed, not its structure.
- **C. Property-based testing on each side (proptest / C fuzzer).** Two
  fuzzers do not share inputs, so it is no differential oracle without a
  coordinating driver, which is A.

## Design

### 1. Handle types (planner, `signature_generator.py`)

A **handle type** is a C struct that is not `mappable_struct_names` /
not projectable for the unit (pointer, union or function-pointer fields), and
that is reachable from a constructor: returned by one as an allocated
pointer or filled by a caller-storage initialiser, or returned by a borrower
on a handle (so parson's `JSON_Object` / `JSON_Array`, reached only through
`json_value_get_object` / `_array`, are handles). Out of scope (my call):
libraries whose constructors do file I/O (microtar `mtar_open`) and
functions returning pointers to static storage (tiny-regex-c
`re_compile`); both stay refused. Planned signatures:

| C shape | Rust plan |
|---|---|
| returns allocated `T *` (constructor, existing `manual_allocation` idiom or callee chain) | `Option<Box<T>>` (NULL is `None`) |
| `const T *p` / `T *p` only read | `&T` (`Option<&T>` if NULL-tested) |
| `T *p` written (existing write detection) | `&mut T` |
| `void f(T *p)` that frees `p` (calls `free` on it or forwards to a free) | `f(p: Box<T>)`; body may be empty (drop) |
| returns `T *` / `U *` pointing into a handle parameter (today: "returned pointer aliases caller-owned data") and exactly one handle parameter | `Option<&T>` / `Option<&mut T>` borrowed from that parameter (elided lifetime) |
| `int init(T *out, ...)` that fills caller storage (all fields written before return; existing output-parameter facts) | constructor `-> Result<T, i32>` (or `-> T` with no status); the C sequence declares `T` on the stack |
| handle parameter `v` stored into a field or element of another handle parameter, directly or via a callee (fixed point, like `resolve_callbacks`), e.g. `json_object_set_value(obj, name, v)` | `v: Box<T>` (moved); the sequence treats `v` as consumed and never uses or frees it again |

Units that are still refused for other reasons stay refused. The Rust type
`T` keeps the C struct name.

### 2. Type unit (synthesis, `unit_synthesis.py`)

The prelude cannot render handle types (their fields do not map). Before the
first function of a library that uses handles, synthesis asks the LLM once
for a **type unit**: Rust definitions for all handle types of the library,
given their C definitions and the planned signatures that use them. It is
admitted like a function (`forbid(unsafe_code)`, `cargo check`) and appended
to the prelude. If it is not admitted, every unit using those types gets
`type_unit_failed`. The type unit is not a counted unit. The deterministic
lane produces no type unit, so these units are LLM-only.

### 3. Sequence specs (`unit_harness.py`)

A new slot kind `handle`: never filled field by field and never printed;
carried by a sequence variable. Function roles, from planned signatures:
constructor (returns `Option<Box<T>>`, no handle input), mutator (`&mut T`),
observer (`&T` returning a scalar / string / tuple / `Result`), borrower
(returns `Option<&T>`), destructor (takes `Box<T>`).

A sequence of length 2..8, drawn with the case seed:

1. one or two constructor calls with random arguments (existing slot
   generation, mined constants and string literals);
2. random calls to mutators, observers and borrowers on live handles; other
   arguments random as today;
3. every observer of each live handle, then its destructor if one exists.

Outputs printed on both sides: every non-handle return and every scalar
output parameter, in order; a `None` handle prints `NULL` and later calls on
it are skipped on both sides (C checks the pointer, Rust the `Option`). A
borrowed handle lives only within one step: observers, mutators and further
borrowers may be called on it there (a mutable borrow when a mutator is
used), then it is dropped, so Rust borrow rules always hold. Handles are
compared only through what observers return.

Each sequence records the functions it called and, per printed line, the
call that produced it. Acceptance and blame follow the b2 rule under
"Decided". A sequence in which C hits a sanitizer error is excluded (as an
input is today); leak detection is off, because an ownership-taking call
that fails in C (e.g. a duplicate key) leaves the caller owning `v`, while
Rust drops it. Edge coverage is measured per function as now; a function under 80%
is `weakly_validated`.

Number of sequences: `validation.differential_test_inputs` (1000) per
library-handle group. Coverage-guided inputs: the existing loop mutates the
constructor arguments of kept sequences. Frozen LLM-written inputs
(`validation.extra_inputs`) are not used for sequences in this change.

### 4. Pipeline, feedback and metrics

- `_feedback_check` runs the group's sequences with seed + 7919 using the
  functions accepted so far, so the mismatch sent back to the model is never
  an acceptance input. Synthesis order within a group: type unit,
  constructors, observers, borrowers, mutators, destructors, so every
  feedback check after the first observer compares real outputs (a
  constructor's own check before any observer exists compares only
  NULL / not NULL; it is re-checked at acceptance with everything).
- Acceptance (`validate_units`) runs per-function specs as today and
  sequence groups for handle units; results land in the same `UnitBehavior`
  records with a new `harness: "sequence"` field and the sequence count.
- Reports and `paper_tables` show handle units in the existing tables plus
  one column/row: units accepted via sequences.
- `scripts/harness_mutation_check.py` applies mutants to sequence-validated
  units too (each mutant run against the group's sequences).

### 5. Tests

- A small C fixture library in `tests/` with a tagged-union value, a
  constructor, a getter, a setter, a borrowing lookup and a free; a correct
  Rust translation must pass, and each of these must be blamed on the right
  functions: wrong getter (only the getter rejected), missing write in the
  setter (only the setter), wrong constructor (every function in its
  sequences). Plus a store-into-parent call (ownership moved) and a
  caller-storage initialiser.
- Planner tests for each row of the table in section 1.
- Existing per-function tests unchanged.

## Left to the builder

- How sequence printing and NULL skipping are shared between `_c_unit` /
  `_rust_unit` and the new sequence renderers.
- Exact detection of free functions and interior-pointer returns, as long as
  it is from the C AST/body like the existing classifiers.
- Prompt wording for the type unit (follow `build_synthesis_prompt`).
- File layout of results under `validation/`.

## Risks

- Random constructor arguments may rarely build interesting values (a random
  string is rarely valid JSON). Coverage-guided mutation of constructor
  arguments and mined string literals are the mitigation; low coverage is
  reported as `weakly_validated`, not hidden.
- The type unit is one LLM decision that gates a whole library's handle
  units; its failure is reported separately so it is visible.
