# Recursive groups and internal helpers in the unit engine

Status: draft for approval (2026-12-19)
Follows: `2026-12-07-api-sequence-validation-design.md` (approved 2026-12-18)

## Intent

The first sequence run (`research/V3_CHANGES.md`, "First sequence run") took
parson from 8 to 21 accepted units. Almost everything left in parson is blocked
by the front end, never by the model:

- The unit engine plans one function per translation unit. A translation unit
  of several mutually recursive functions gets a plan for its first member
  only, and the dependency gate then waits forever for the others. parson's
  destructors (`json_value_free`, `json_object_free`, `json_array_free`,
  `json_object_deinit`) block 28 units this way; object insertion
  (`json_object_add`, `json_object_grow_and_rehash`) and the parser
  (`parse_value`, `parse_array_value`, `parse_object_value`) block more.
- Internal (`static`) helpers whose own signature cannot be planned block their
  public callers: `json_value_init_array` waits on `json_array_make`, which
  stores a back-pointer to its wrapping value. No sequence can build an array
  or object, so 15 array/object functions were never exercised.

The user approved the direction on 2026-12-19: translate a recursive group in
one model call and test each member; treat an internal helper as part of the
function that calls it.

## Goals

1. A recursive group is one unit: one prompt with every member, one response
   defining every member, each member admitted against its own signature and
   validated by the harness that fits it (per-function inputs or sequences).
2. An internal helper that cannot be accepted on its own is written by the
   model as a private function inside its caller's translation. The caller's
   public boundary is what gets tested.
3. A handle function with no idiom pattern is planned when it is eligible (the
   deferred minor from the sequence work: `json_array_free`).

## Non-goals

- No change to the headline metric (fully safe accepted translation units) or
  to how a single-function unit is synthesized or validated.
- No new handle analysis: roles, signatures and sequences stay as approved.
- No support for the parser's `&mut &str` cursor in the harnesses.

## Anti-goals (failure even if it works)

- A bundled helper counted as an accepted unit. It is never tested at its own
  boundary, so it must not inflate the headline number.
- Bundling used to get around a refusal that is about safety rather than about
  a signature: mutable global state, `unsafe` required, file I/O, callbacks.
  Those helpers keep blocking their callers.
- Any change to legacy (v1/v2) runs.

## Approaches considered

**Recursive groups.**
(a) *One call per group* (chosen): every member in one prompt; the response
must define each. Mutual recursion compiles only when all members exist, so
this is the shape the code already has.
(b) One member at a time with stub declarations for the others: needs
`todo!()` stubs that the policy forbids, and a wrong stub signature cascades.
(c) Break the cycle by hand per library: not general (printf, tiny-regex-c and
tinyexpr have groups too).

**Helpers.**
(a) *Bundle into the caller* (chosen, approved): the model writes the helper
as a private `fn` with a signature of its choice; only the caller is tested.
(b) Plan a safe signature for each helper (e.g. infer `Weak` for
back-pointers): a new analysis per pattern, and the parent back-pointer has no
signature the planner can choose without fixing the type design the model owns.

**Counting.** (a) *A group counts as one unit, accepted only when every
planned member is accepted; a bundled helper counts as not accepted* (chosen,
conservative, unchanged metric). (b) Count functions instead of units: changes
the headline metric mid-evaluation.

## Design

### Which helpers are bundled

A callee `H` of a unit `U` is **bundled into U** when all hold:

- `H` is internal: declared `static` in the C source (new `FunctionInfo.is_static`,
  from libclang's storage class).
- `H` cannot be accepted on its own: its plan was refused for a signature
  reason (pointer role or aliasing not resolved, no safe type mapping, returned
  pointer aliases caller data, a new handle made from another), or its unit
  ended `not_harnessable`, `untestable_no_constructor`,
  `untestable_no_observer` or `not_exercised`.
- `H` was not refused for a safety reason (mutable global state,
  `unsafe_required`, file I/O, callbacks); and every callee of `H` is itself
  accepted or bundleable (the closure is bundled together).

A helper refused at planning is bundleable from the start. A planned helper is
tried on its own first (synthesis order already puts callees first); only if
it ends in one of the untestable statuses above does it become bundleable for
its callers, which are synthesized after it. Model failures (`compile_failed`, a failed behaviour check) are not reasons to
bundle: the helper was tried and lost.

The first caller whose translation is accepted carries the helper's code. Later
callers see the helper's Rust signature among the callees, as for any accepted
function. If that first caller is not accepted, the next caller carries it.

### Recursive groups

`MigrationPlan` gains `members: list[MemberPlan]` (function, target signature,
handle role, handle types, status, reason), filled for a unit of more than one
function. The unit's own fields describe the group as a whole. A member whose
signature cannot be planned is allowed only if it is bundleable by the rule
above (a private helper of the group); otherwise the group is refused with that
member's reason. Eligibility: every member eligible, or bundleable.

Synthesis: one prompt listing each member's C body, target signature and role,
plus the bundled helpers' C bodies with "write these as private functions".
Admission checks every planned member's signature and compiles the response
as one block. Calls between members do not count as missing dependencies.
Best-of-3 samples and retries apply to the group as a whole.

Validation: each planned member is validated with the harness that fits it
(the per-function harness, or sequences for handle roles, where members join
the library's sequence group). The group is accepted iff every planned member
is accepted. Behaviour feedback names the failing member.

### Reporting

- Unit outcomes as today, one per unit; a new `bundled` status for a helper
  carried by an accepted caller, with the caller's unit id.
- Metrics: `bundled_unit_ids` and `recursive_group_unit_ids` (accepted groups).
- The headline metric is unchanged; bundled helpers are not in it.

### Gating

On only in v3 configs: a new flag `translation.unit_bundles` (default false,
true in `research/v3_*.yaml`), like `handle_sequences`. The planner change for
item 3 (no-pattern handle functions) sits behind `handle_sequences`.

## Expected effect (development data)

parson: the destructor group, insertion group and parser (bundled into
`json_parse_string`) unblock most of the 64 `dependency_missing` handle units;
`json_array_make` / `json_object_make` let sequences build arrays and objects.
tinyexpr gains nothing from bundling (its constructors are refused for safety
reasons); its destructor pair becomes plannable. printf and tiny-regex-c gain
their recursive groups. A development run on parson, tinyexpr, printf and
tiny-regex-c with the response cache, then the v3 freeze.

## Left to the builder

- How member plans are rendered in the prompt and how the response is split
  per member for admission and the sequence group.
- The `static` detection fallback when libclang is unavailable.
- Exact wording of the new reasons and statuses.
