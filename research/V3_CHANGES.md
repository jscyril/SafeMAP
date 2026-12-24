# SafeMAP v3: front-end changes

v2 refused about 311 of 356 held-out units before any translation. v3 widens
the front end so more units reach translation; acceptance still requires the
unchanged checks (cargo check, tests, per-unit Clippy, differential testing
against the sanitized C oracle).

## Changes

Bugs fixed:

- **libclang crash on typedef'd array parameters** (`va_list`). sds and printf
  silently fell back to the regex parser. `c_analyzer._clang_parameter`.
- **CRLF sources**: libclang byte offsets were applied to text read with
  newline translation, so function bodies were taken from the wrong place
  (printf.c). Bodies are now sliced from raw bytes.
- **Integer casts flagged as pointer casts**: `(size_t)len`, `(int)pad` were
  "unsupported". Only casts of pointers are now. `eligibility._casts_pointer_to_integer`.
- **Casts dropped by deterministic synthesis**: `(int)f(x)` and `(double)a / b`
  lost their casts. Rules that return an expression now refuse casts.
- **Harness name collision**: a C parameter named `r`, `v` or `e` collided with
  harness variables; parameter variables are now `sm_p_<name>`.

Wider analysis:

- **Read-only globals**: a non-const global that no function writes is
  treated as a constant (`GlobalInfo.written`). Arrays of `const` elements are
  immutable.
- **Allocator hooks**: a function-pointer global initialized to
  `malloc`/`free`/... is treated as that allocator in units that only call
  it; units that assign it still count as touching state
  (`GlobalInfo.allocator_hook`). Assumption: the harness never installs
  custom allocators.
- **memcpy/memmove/memset** no longer force `unsafe_required`; on planned
  slices they become `copy_from_slice`, `copy_within`, `fill`.
- **Struct handles**: a non-const pointer used only through `->` is `&T`, or
  `&mut T` when a field is written.
- **Pointers passed on**: a pointer only passed to other functions takes the
  role of the callee's parameter, resolved bottom-up to a fixed point
  (`pointer_classifier.resolve_passed_pointers`). A small table of read-only
  libc string functions is included.
- **String cursors**: a `const char *` scanned with `++` or indexing, with no
  length partner, that never escapes, plans as `&str` (`c_string_cursor`).
- **Borrow idioms**: plain `&T`/`&mut T` roles count as plan patterns, so such
  units are planned (previously rejected with no stated reason).
- **String fields**: `char *` struct fields map to `Option<String>` (NULL is
  `None`); the harness builds and compares them on both sides. Assumption:
  the field holds NUL-terminated text, as for `const char *` parameters.

- **Pointers to whole arrays**: `state_t *` (`uint8_t (*)[4][4]`) plans as
  `&mut [[u8; 4]; 4]` (`array_reference`); the harness builds, passes, and
  prints nested arrays on both sides.
- **String cursors are plain `char` only**: `const uint8_t *` key and buffer
  pointers are bytes, not NUL-terminated text.

Harness and planner fixes found by the first guided run:

- **Early stop on undefined inputs**: once more than half a unit's inputs
  are undefined in C, the unit cannot pass; the oracle stops restarting case
  by case (same verdict, much faster on sds).
- **C integer literals**: constant mining parsed `"0123456789"` (inside a
  string) as a number and crashed the semver run; strings are skipped and
  octal/hex literals are parsed as C does.
- **Program hooks**: printf.c expects the program to define `_putchar`.
  Missing symbols are linked to stubs that report a runtime error and abort,
  so inputs reaching them are undefined and other units are tested normally.
  (Ignoring unresolved symbols instead made the C binary fail to start, which
  looked like a defined abort on every input: unsound, and rejected.)
- **ctype predicates**: `return isalpha(c);` returns an unspecified nonzero
  value (glibc: 1024), so such units plan a `bool` return.
- **C strings without NUL**: plans for `char *` string parameters state that
  the end of the `&str` stands for the terminating `'\0'`.

Providers:

- `llm.fallbacks` lists providers to use, in order, once one is out of quota.
  A daily-quota 429 moves on at once (per-minute limits are still retried);
  ordinary errors never switch. Each unit records the models that answered
  (`synthesis/summary.json`, `models`), and switches are logged in
  `synthesis/provider_switches.json`. A result produced by more than one model
  must report the mix.
- Requests send a `User-Agent`; Groq's edge rejects the urllib default.
- The CLI reads `.env` (shell variables take precedence).

## Effect on development data (front end only)

`scripts/front_end_funnel.py` over the ten v2 held-out libraries (now v3
development data):

| | Units | Candidates | Planned |
|---|---:|---:|---:|
| v2 | 356 | 183 | 50 |
| v3 | 353 | 250 | 106 |

The unit count drops by 3 because sds and printf are now parsed by libclang
instead of the regex fallback, which had invented functions. The no-LLM lane
is unchanged (6 accepted): deterministic rules cover few shapes, so the new
units need the LLM lane.

## First guided run (development data)

`research/v3_development.yaml`, gemini-3.5-flash-lite (no fallback used),
one run, before the "found by the first guided run" fixes above:

| Library | v2 accepted | v3 accepted |
|---|---:|---:|
| microtar | 2 | 2 |
| parson | 3 | 6 |
| sds | 2 | 4 |
| tinyexpr | 21 | 21 |
| argparse | 0 | 2 |
| json-parser | 1 | 1 |
| printf | 0 | 0 |
| semver | 3 | 17 |
| tiny-AES-c | 1 | 7 |
| tiny-regex-c | 4 | 5 |
| Total | 37 / 356 | 65 / 353 |

v2 is the amendment-3 result (per-unit Clippy, run 1). semver was rerun
after the literal fix.

## Second guided run (development data)

Same configuration, with all fixes above. gemini-3.5-flash-lite answered
every request (84 units); no provider switch.

| Library | Run 1 | Run 2 | Gained in run 2 |
|---|---:|---:|---|
| microtar | 2 | 2 | |
| parson | 6 | 6 | |
| sds | 4 | 4 | |
| tinyexpr | 21 | 22 | `negate_logical_not` |
| argparse | 2 | 2 | |
| json-parser | 1 | 1 | |
| printf | 0 | 2 | `_strnlen_s`, `_is_digit` |
| semver | 17 | 17 | |
| tiny-AES-c | 7 | 7 | |
| tiny-regex-c | 5 | 8 | `matchalpha`, `matchwhitespace`, `matchcharclass` |
| Total | 65 / 353 | 71 / 353 | |

No unit accepted in run 1 was lost. The printf and tiny-regex gains follow
from the program-hook stubs, the ctype `bool` rule and the NUL constraint;
`negate_logical_not` was a translation error in run 1 and is likely model
variance. `matchmetachar` still fails differential testing. printf's other
13 units need the callback parameter (`out`), which is not supported yet.

## Third guided run (development data)

Commit `f49358e`, same configuration; gemini-3.5-flash-lite answered every
request (84 units), no provider switch. 71 / 353 accepted, with two changes
from run 2: tiny-regex-c gained `matchmetachar` (9), and tiny-AES-c lost
`InvMixColumns` (6), whose translation differed from C on all 1000 inputs
(model variance). Raw outputs:
`SafeMAP_versions/v3/raw_runs/run3` (runs 1 and 2 were in `/tmp` and were
lost in a reboot; only the tables above remain).

**v3 on development data, three runs: 65–71 / 353** (v2: 36–37 / 356).

## After the SQJ rejection (2026-12-01)

The editor's concerns: about 10% coverage, evidence from few projects, and
mutants that survive the acceptance check. Changes in response:

Stronger behavioral validation (`validation/coverage_guided.py`):

- **Coverage-guided inputs.** The C oracle is built with SanitizerCoverage
  (`trace-pc-guard,pc-table`) on the target functions only. Inputs that reach
  a new edge of the function are kept and mutated for up to six rounds of 400
  candidates. Mutations use the C body's character and string literals
  (keywords, delimiters), integer constants and boundary steps. The kept
  inputs are added to the unchanged seeded random cases. In the v1 mutation
  study 12 of 13 survivors were input gaps.
- **Coverage reported per unit**: `edges`, `random_edges_covered`,
  `edges_covered`, `guided_cases` in `unit_behavior.json`. A passing unit
  below 80% edge coverage is flagged `weakly_validated` (still accepted;
  reported separately). Generator id `safemap-unit-harness-v2`.
- `scripts/harness_mutation_check.py --random-only` gives the v2 harness as a
  baseline for the same mutants.

More units reach translation:

- **Callback parameters** (C's closure idiom, `pointer_classifier.resolve_callbacks`):
  a function-pointer parameter that is only called or forwarded becomes
  `&mut dyn FnMut(..)`, and a `void *` context that is only handed to it is
  dropped (the closure captures it). Greatest fixed point, so mutually
  recursive formatters resolve. The harness passes a recording callback in C
  and a recording closure in Rust; every call and its arguments are part of
  the compared output, and the callback returns its call count.
- **Pointers passed around call cycles** (recursive descent): a second,
  optimistic pass of `resolve_passed_pointers` takes the greatest fixed point.
- **`(void)p;`** is not a use; a pointer parameter that is never used is a
  read-only borrow.
- **Bug: slice lengths.** Every length-named parameter was dropped from the
  Rust signature whenever any slice existed, and the slice was paired with the
  first length-named parameter (`maxlen` instead of `len`). The pairing now
  prefers the parameter right after the pointer and only that one is dropped
  (`PointerFact.length`).

Less model variance:

- **Behavioral retries** (`translation.max_behavior_retries`, 2 in the v3
  configurations, 0 by default so v2 configurations reproduce): a compiled
  LLM unit that fails differential testing gets the first counterexample back.
  The feedback check uses seed `validation.seed + 7919`, so the inputs shown
  to the model are never the acceptance inputs.

Front end on development data (`scripts/front_end_funnel.py`): candidates
250 -> 271, planned and harnessable 106 -> 110 (printf 3 -> 7). Most new
tinyexpr candidates stop at the planner: `struct state` has pointer fields.

LLM-written inputs (`validation/llm_inputs.py`, `scripts/generate_llm_inputs.py`):

- For a function still below 80% edge coverage after random and
  coverage-guided inputs, a model reads the C function (never a
  translation) and writes inputs aimed at the branches not yet taken, two
  rounds of 16. An input is kept only if it reaches a new edge. Model
  replies are type- and range-checked per slot; anything else is refused,
  not clamped.
- The inputs are generated **once per corpus, before any translation**, and
  frozen in a JSON file keyed by the C file's hash, the function and the
  target signature (`validation.extra_inputs`). Every lane is tested on the
  same inputs, final acceptance alone uses them (the feedback check never
  does), and runs are reproducible without the model. A unit tested with
  them reports `llm_cases` and generator `safemap-unit-harness-v2+llm-inputs`.
- `scripts/harness_mutation_check.py --extra-inputs FILE` measures what they
  add against the same mutants.
- Limitation: ablation lanes whose plans give a different signature get no
  frozen inputs for that unit.

Best-of-k sampling (`translation.behavior_samples`, 3 in the v3
configurations, 1 by default so earlier configurations reproduce): a unit
whose LLM translation does not pass the feedback check after its behavioral
retries gets a further independent sample at `sample_temperature` (0.7). The
first sample that passes the feedback check is kept, otherwise the one with
the fewest mismatches. Selection uses only the feedback seed, so acceptance
inputs stay unseen. Each unit records `samples` in `synthesis/summary.json`.
Report the result as best-of-3 next to the single-sample runs 1-3.

Positioning. A survey of 34 LLM C-to-Rust translators (Hassnain, "Re-Testing
LLM-Based C-to-Rust Translations Against Their Original C", arXiv 2611.23839)
found that the tools' own checks accepted 86 defective translations, 81 of
them because no checked input exposed the defect, and that only one tool
reported testing its check. Its recommendations are what SafeMAP's
acceptance check already does: compare every output against the C on inputs
the repair loop never saw (seed + 7919 for feedback), exclude only inputs
with C undefined behavior, and test the check (mutation analysis of every
accepted unit). Cite it in the resubmission. Related input generation:
ACToR (arXiv 2510.03879, adversarial input search) and RustAssure
(ASE 2025, differential symbolic testing).

Claude Code as a provider (`llm.provider: claude_code` or
`claude_code_agent`, `ClaudeCodeClient`):

- Requests go to `claude -p` inside a bubblewrap sandbox that holds only a
  fresh working folder, the Claude Code binary and, for the agent, the Rust
  toolchain read-only. The SafeMAP repository, `~/.claude` (memory,
  transcripts, settings, CLAUDE.md) and MCP servers are not visible; only the
  login file is bound in. SafeMAP's system prompt replaces Claude Code's.
- `claude_code`: no tools; answers SafeMAP's prompts
  (`research/v3_development_claude_code.yaml`, Sonnet 4.6).
- `claude_code_agent`: file and shell tools on a Cargo crate, used only with
  `--mode llm_only` (`research/v3_agent_baseline.yaml`): the agent gets the
  direct lane's prompt (C sources, planned signatures and types, nothing of
  SafeMAP's analysis), may build and test, and its `src/lib.rs` is scored by
  the unchanged per-unit acceptance check. Full transcripts are kept in
  `llm.transcript_dir`; check them for network use (the network is shared
  because the API needs it).
- The CLI does not expose temperature or max_tokens: every request,
  including the first best-of-k sample, uses Claude Code's default. Usage
  limits abort the run as a provider outage (resume from the checkpoint).
- Report it as: "Claude Sonnet 4.6 (`claude-sonnet-4-6`) through the Claude
  Code CLI v2.1.334 in non-interactive mode, sandboxed, with SafeMAP's system
  prompt and no settings or MCP servers; [no tools | file and shell tools];
  sampling temperature was the CLI default and could not be set."

## Claude Code development run and buffer typing (2026-12-04)

**cc_run1** (`research/v3_development_claude_code.yaml`, Sonnet 4.6 through
the Claude Code CLI 2.1.334, best-of-3): **79 / 353** accepted (Flash-Lite
run 3: 71). argparse 2, json-parser 1, printf 2, semver 21, tiny-AES-c 7,
tiny-regex-c 9, microtar 2, parson 8, sds 4, tinyexpr 23. Raw outputs:
`SafeMAP_versions/v3/raw_runs/cc_run1` and `cc_run1_part2`. Of the 68 units
not accepted in the first six libraries, 49 never reached the model (front
end), 8 were excluded for C undefined behaviour on most inputs, and 1 was a
wrong translation, so the front end, not the model, limits acceptance.

Front-end changes in response (general C patterns, not per-library rules):

- **Constant-extent buffers.** A pointer whose every use is a subscript
  bounded by a constant (`buf[i]` under `for (i = 0; i < N; ...)`, a literal
  index) or a mem* call with a constant size gets extent N
  (`c_analyzer._inferred_extent`, libclang constant evaluation, so macros
  and `#if` configuration are resolved). It is planned `&[T; N]` /
  `&mut [T; N]`. Plain `char *` is excluded (a string, not a 1-byte array).
  Fixes `iv: &str` in tiny-AES-c, whose short random strings made C read
  past the end on half the inputs.
- **Strings edited in place.** A plain `char *` used only through library
  string calls (`strcat(s, ..)`, `memmove(s + i, ..)`, `strlen(s)`),
  subscripts, or passed whole to a project function taking a string is
  `mutable_c_string` (`&mut String`) when written, else `&str`
  (`Option<&str>` when checked for NULL). Stored, returned, moved or aliased
  pointers (`p = strchr(s, c)`) are not resolved. The harness gives the C
  call a 4096-byte zeroed buffer holding the input and compares the string
  after the call; writing past the buffer is C undefined behaviour.
- **Write detection.** `buf[i] ^= x` and other compound assignments now
  count as writes, and `buf[i] == x` no longer does (two read-only slices
  were planned `&mut`).
- **Harness.** Fixed-size byte arrays are filled with random bytes on half
  the inputs; text padded with zeros left the tail of a key always 0, and a
  translation that skipped the last byte passed.

- **NULL test in a ternary.** `return p ? p->count : 0;` was read as the
  pointer escaping; it is a truth test like `if (p)`. Unlocks parson's
  `json_value_get_type`, `json_type`, `json_array_get_count`,
  `json_object_get_count` (no C undefined behaviour on any input).
- **String read cursors.** A `const char **p` whose every use, on the clang
  AST with macros expanded, is a cursor use (`**p`, `(*p)++`, `*p += n`,
  `*p = q`, `*p` read) or is handed on to another such parameter
  (fixed point over the call graph) is planned `&mut &str`. A cast of `*p`,
  `&*p`, or `p` itself moved, stored or compared leaves it refused. The
  harness passes a cursor into its own copy of the input and compares the
  return value and how far the cursor moved (`cur - buf` in C, the pointer
  difference in Rust); a translation that returns the right number but
  leaves the cursor one byte short fails. Unlocks parson `skip_quotes`,
  `get_quoted_string` and printf `_atoi` (no C undefined behaviour on any
  input). parson's `parse_*_value` lose this issue but stay refused on their
  `JSON_Value *` return; `parse_utf16` also writes through `char **processed`.

Front end on the ten development libraries: 110 -> 124 planned units, 123
harnessable (`re_print` takes an array of structs). New: semver
`concat_char`, `concat_num`, `strcut`, `semver_clean`, `semver_render`;
tiny-AES-c `XorWithIv`. Not covered: extents from index arithmetic
(`KeyExpansion`), so `AES_init_ctx_iv` still passes a short `key` (C
undefined behaviour on every input).

Not attempted: field-level typing of the remaining structs. What blocks them
is data-structure design, not a missing rule: parson's tagged union
(`json_value_t.value`), hash table (`names`/`values`/`cells`) and value
arrays; microtar's function-pointer fields and `void *stream`; regex_t's
char/pointer union; argparse's `argv`/`usages`. A union's members share
storage, so the harness cannot set them independently, and a table or tree
is valid only when built through the library's own functions. Per-function
differential testing cannot validate these units; it would take module-level
translation tested through the public API.

Also not attempted: typing returned pointers (46 refusals "returned pointer
aliases caller-owned data"). On the development set every unit refused only
for this returns a pointer to a struct that is refused for its own fields:
parson's and json-parser's `JSON_Value`/`json_value` (tagged unions; the
`json_value_init_*` constructors allocate, so the label is inaccurate for
them), tiny-regex-c's static `regex_t` array (union), tinyexpr's
`te_variable` table entry (`void *`). Returned `char *` is already planned
`Option<String>`. A rule here would unlock no unit until those structs are
typed. `char **argv` lists (sds `sdsjoin`, argparse) are likewise left: every
such unit is refused for other reasons.

## Library-built structs tested through call sequences (2026-12-18)

Design: `docs/superpowers/specs/2026-12-07-api-sequence-validation-design.md`.
On in the v3 configs (`translation.handle_sequences: true`); off by default,
so legacy and v1/v2 runs are unchanged. The unit engine and the direct-LLM
contract use it; the deterministic lane cannot (no type unit).

- **Handle types** (`safemap/analysis/handle_types.py`). A struct the
  per-function harness cannot build field by field (union, struct-pointer or
  function-pointer field) that the library itself produces: an allocating
  constructor returns it (also through allocator-hook globals such as
  `parson_malloc`), an initializer fills every field of caller storage, or a
  borrower returns a pointer from a field of the only handle parameter
  (also `c ? p->f : NULL` and a call to another borrower). Function roles:
  constructor, initializer, observer, borrower, mutator, destructor.
  Parameter kinds: `free` (passed to `free`/a free hook/a destructor),
  `consume` (stored into a field or element of another handle, directly or
  through a callee), `write`, `read`; a `const T *` is never written;
  freeing or consuming `p->field` writes `p`. No role (stays refused):
  file I/O (spec), a new handle made from another (`json_value_deep_copy`,
  `json_*_make`), nested borrows (`json_array_get_object`). Handle types are
  never projected.
- **Signatures**: constructor `-> Option<Box<T>>`; initializer drops the
  out-parameter, `-> Result<T, i32>`; `&T` / `&mut T` (`Option<..>` when
  NULL-tested); destructor and consumed values `Box<T>`; borrower
  `Option<&mut U>` when the library has a mutator of `U`, else `Option<&U>`.
- **Type unit**: the LLM defines all handle types of a library once
  (`synthesis/type_unit.json`), admitted with `cargo check`; if refused,
  every handle unit is `type_unit_failed`. Synthesis order: other units,
  then constructors, initializers, observers, borrowers, mutators,
  destructors, with a handle callee moved before its caller.
- **Sequences** (`safemap/validation/sequence_harness.py`), one group per
  library: 1-2 producer calls, random observer / mutator / borrower calls
  (an observer after every producer and mutator; a mutation is repeated with
  probability 1/2, reaching "full" and duplicate paths; a borrow lives for
  1-3 calls of its step; at most 2 nested borrows, since parson's
  `json_value_get_parent` returns its own type), then up to 4 observers and a destructor per live
  handle. Length 2-8 before the final step; `differential_test_inputs`
  sequences, seed `validation.seed` (feedback: seed + 7919). String arguments
  use the function's own literals 30% of the time. A NULL handle prints
  `NULL` and later calls on it `SKIP` on both sides. ASan + UBSan, leaks off.
- **Blame (b2, per function)**. A differing sequence is rerun once per
  non-producer function with all its calls removed. Removal is per function,
  not per call: the generator repeats observers, so removing one call of a
  wrong getter never fixed the sequence. One fixing removal blames that
  function; none blames every function in the sequence; several are
  suspects, explained by one already blamed unambiguously elsewhere, else all
  blamed. Up to 100 differing sequences are analysed; the rest are explained
  by a blamed function or blame everything they call.
- **Accepted** iff exercised (some printed output depends on one of its
  calls; a NULL or failed producer result does not count) in a compared
  sequence and never blamed. Destructors: called in compared sequences,
  "accepted, no observable output". New statuses: `untestable_no_constructor`,
  `untestable_no_observer`, `not_exercised`, `type_unit_failed`. Edge
  coverage per function (SanitizerCoverage pc-table entries named with `nm`)
  over defined sequences; below 80% is `weakly_validated`.
- **Reports**: `sequence_validated_unit_ids`, `no_observable_output_unit_ids`
  in metrics; a "Sequence Validation" table in the benchmark summary and paper
  tables. The headline metric is unchanged (fully safe accepted units).

- **Restarts** (operational, not a method change). With `SAFEMAP_LLM_CACHE`
  set, LLM responses are stored on disk and an identical request is answered
  from the store, so a run restarted after a usage-limit stop replays the
  calls it already made instead of starting a library over (Claude Code's
  5-hour window covers about half of parson). Not used by the agent
  baseline. Translation units are now numbered independently of Python's
  hash seed (Tarjan's search visited callees in set order), so a restarted run
  sends the same prompts in the same order.
- **Harness size.** The first parson run stopped twice on memory: unbounded
  nested borrows made 7-9 MB Rust harnesses (each borrow renders the rest of
  its step in both arms), and one 1000-arm function took rustc to 8 GB. With
  the 2-level cap and one function per sequence, the parson harness is
  2.7 MB and compiles with rustc at 0.6 GB.

Known limits. A constructor fault that only one observer can see is
indistinguishable from that observer being wrong; b2 blames the observer and
accepts the constructor. Coverage-guided mutation of producer arguments is not
implemented (coverage is measured and reported). Sequence arguments are
scalars, strings and handles only. On the development corpus only parson
(`json_value_t`, `json_object_t`, `json_array_t`) and tinyexpr (`te_expr`) have
handle types; json-parser's `json_value` is built only by `json_parse` with
settings callbacks and stays refused.

## First sequence run (development data, 2026-12-19)

**seq_run1** (`research/v3_development_claude_code.yaml`, Claude Code CLI
2.1.352-353, parson and tinyexpr only; raw outputs in
`SafeMAP_versions/v3/raw_runs/seq_run1`): parson **21** accepted units (cc_run1:
8), **12** of them through sequences (constructors `json_value_init_null`,
`_boolean`, `_number`; observers `json_value_get_type`, `_get_number`,
`_get_boolean`, `json_type`, `json_number`, `json_boolean`,
`json_object_get_count`, `json_object_get_name`, `json_array_get_count`).
tinyexpr **23** (unchanged): its type unit was refused, see below.
No destructor was accepted, so no "no observable output" acceptances.

What limits parson now (front end, not the model):

- **Recursive groups.** The unit engine plans one function per translation
  unit. parson's three mutually recursive groups get a plan for one member
  only: the destructors (`json_value_free`, `json_object_free`,
  `json_array_free`, `json_object_deinit`), insertion (`json_object_add`,
  `json_object_grow_and_rehash`) and the parser (`parse_value`,
  `parse_array_value`, `parse_object_value`). 28 units wait on
  `json_value_free` alone (`dependency_missing`: 64 handle units in all).
- **Internal handle helpers.** `json_value_init_array` / `_object` call
  `json_array_make(wrapping_value)` / `json_object_make`, refused as "a new
  handle made from another" (the rule meant for deep copies). Without them no
  sequence builds an array or object: 15 array/object functions were
  `not_exercised`.
- A handle function with no idiom pattern is refused even when eligible
  (`json_array_free`: "Handle parameters are typed through the library's own
  API").

tinyexpr: the type unit was refused because the model's doc comments said
"without unsafe casts"; comments are now ignored by that check (cargo check
still enforces `forbid(unsafe_code)`). Even with types, tinyexpr's
constructors are refused (`te_compile`: `variables` escapes; `new_expr`), so
its handle units would be `untestable_no_constructor`.

The run needed four restarts (two usage-limit stops, two memory kills);
see the restart and harness-size notes above.

## Recursive groups and internal helpers (development data, 2026-12-19 to 2026-12-21)

Design: `docs/superpowers/specs/2026-12-19-recursive-groups-and-helpers-design.md`,
flag `translation.unit_bundles`. A recursive group (several mutually recursive
functions) is planned, written and accepted as one unit; a refused `static`
helper whose refusal is only about its signature is written privately inside
each caller. Group members are tested one by one and merged; a `static` member
that no sequence calls on its own is tested through the members that call it
(C code outside the file cannot call it either), as long as no member fails
and one passes (`caller_tested_member_ids`).

Runs on parson and tinyexpr (`safemap_guided`, `research/v3_development_claude_code.yaml`,
Claude Sonnet 4.6; outputs in `SafeMAP_versions/v3/raw_runs/bundle_run*`).
printf and tiny-regex-c were left out: their groups stay refused.

| Run | Commit | Change | parson | tinyexpr |
|---|---|---|---|---|
| cc_run1 | d831938 | v2 method | 8 | 23 |
| seq_run1 | f7f4a36 | call sequences | 21 | 23 |
| bundle_run1 | fbd1b3f | groups and helpers | 8 | 23 |
| bundle_run2 | 5759549 | type unit fixes | 51 | 23 |
| bundle_run3 | 31d88c1 ¹ | lifetimes, timeout, static members | 41 | 23 |
| bundle_run4 | 54371c1 | run 3 re-scored: blame fix | **56** | 23 |

Accepted units out of 138 (parson) and 37 (tinyexpr). ¹ Same code as
04a0250; only documents changed.

- bundle_run1 lost both type units: parson's opened with `#![allow(...)]`
  (an error after the struct prelude), tinyexpr's redefined the prelude struct
  `state`. Allow lines are now dropped and the prompt names the structs the
  crate already defines; the type unit also gets one retry with the error.
- bundle_run2: 32 of 36 blocked parson units traced to two units.
  `json_object_getn_value`'s planned signature needs a lifetime to compile and
  the model's `<'a>` version was refused 12 times (the signature check now
  ignores lifetimes); the `json_object_add` group timed out at 600 s (now
  1200 s).
- bundle_run3 compiled all three parson groups and `json_parse_string`, but
  fell to 41: the parse functions are wrong (`json_parse_string_with_comments`
  builds a value from `"0x32"`, C returns NULL), and since producers are never
  removed in b2 blame, every function in those sequences was blamed. A
  producer whose own printed result is the first difference now takes the
  blame alone (a constructor bug seen only through later observers still
  blames the whole sequence).
- bundle_run4 replays run 3's model answers (1 new call): +15 against run 3,
  none lost. The destructor group (`json_value_free` with three static
  members) is the first accepted group. 47 of 56 are sequence-validated; 3
  bundled helpers.

Still limiting parson: the parse functions themselves (translation bugs);
the parser and `json_object_add` groups compile but cannot be driven in
sequences (`&mut &str` and `Option<&mut i8>` parameters); 7 array functions
are `not_exercised` (no sequence printed an output that depends on them);
`json_value_init_string_with_len` hits C undefined behaviour on most
sequences. tinyexpr is unchanged: `te_compile` stays refused, so nothing
builds a `te_expr` and its destructor group is `untestable_no_constructor`.

Cost of running under the Claude Code 5-hour limit: bundle_run3 took 27
restarts over two days, and two thirds of each window went to re-testing
after a restart; the cargo build output filled the disk (95 GB). Behaviour
verdicts are now cached (`SAFEMAP_VALIDATION_CACHE`), model timeouts are
cached, a full disk stops the run instead of recording the library as
failed, and `target` directories are deleted once a library is done.
bundle_run4 took 65 minutes.

Held-out protocol decisions (2026-12-20, before the freeze; see
`research/V3_EVALUATION_PROTOCOL.md`): SafeMAP and the agent baseline run
once each, the direct LLM baseline three times, and no response cache is
used. (The cache rule changed on 2026-12-23: each run has its own empty cache,
only to resume itself. On 2026-12-24 SafeMAP and the agent baseline were
raised to three runs each.)

**Best-of-3 was best-of-2 under the response cache** (found 2026-12-23). The
second and third samples send the same request, so the cache answered the third
with the second's text: identical in 8 of 8 units with three samples in
bundle_run2, 106 of 106 in bundle_run3 and 5 of 5 in bundle_run4 (seq_run1: 5
of 8; cc_run1, no cache: 1 of 8). The seq_run1 and bundle_run* numbers above
may therefore be slightly low. A request repeated within a run is now asked
again and stored separately. bundle_run5 repeats bundle_run4 with this fix, as
the Sonnet 4.6 side of the model comparison with Sonnet 5.5 (s55_run1).

## Model comparison before the freeze (development data, 2026-12-23)

parson and tinyexpr, `safemap_guided`, commit 803acbc (s55_run2: fd45a4b, same code).

| Run | Model | parson | tinyexpr | Model calls | Output tokens |
|---|---|---|---|---|---|
| bundle_run5 | Sonnet 4.6 (mostly replayed answers) | 56 | 23 | 165 | 794,715 |
| s55_run1 | Sonnet 5.5 (empty cache) | 47 | 23 | 181 | 65,008 |
| s55_run2 | Sonnet 5.5 (empty cache) | 48 | 23 | 182 | 66,251 |

Independent third samples did not change the Sonnet 4.6 score. Sonnet 5.5's
string type does not store the C length, so `json_value_init_string_with_len`
with a length that includes the terminating NUL reports 9 where C reports 10;
the error shows only through later observers, so whole sequences are blamed.
As a diagnosis only, re-scoring both crates without that constructor gives 58
(Sonnet 5.5) and 57 (Sonnet 4.6); the scores of record are 47 and 56.

Rule set before the second Sonnet 5.5 run (s55_run2, empty caches): switch to
Sonnet 5.5, baselines included, if it scores 56 or more on parson; otherwise
stay on Sonnet 4.6. Both Sonnet 5.5 runs are reported.

Decision 2026-12-24, overriding that rule while s55_run2 was still running and
unscored: the held-out evaluation uses Sonnet 5.5 for every LLM configuration,
because of cost. Claude Code's own cost figures average $0.013 per call for
Sonnet 5.5 (s55_run1) and $0.082 for Sonnet 4.6 (the answers cached for
bundle_run5), about 6 times less. Sonnet 5.5 had scored lower on parson (47
against 56), and s55_run2's string type also lacks the C length.

s55_run2 then scored 48 on parson, so the rule would have kept Sonnet 4.6. It
accepts every unit s55_run1 did, plus `get_quoted_string`, and fails the same
11 units that Sonnet 4.6 passes, with the same length error: repeatable, not
run-to-run noise. Both runs pass `json_parse_string` and
`json_parse_string_with_comments`, which Sonnet 4.6 fails.

Reasoning effort: the runs above use Claude Code's default (nothing was
passed). `llm.effort` now passes `--effort`, and is part of the response cache
key. s55_high_run1 is one run of Sonnet 5.5 at high effort with empty caches
(`research/v3_development_sonnet55_high.yaml`). Rule set before it: freeze with
high effort, baselines included, if it scores 56 or more on parson and costs
at most half of Sonnet 4.6 per call ($0.041); otherwise freeze Sonnet 5.5
without it. The run is reported either way.

s55_high_run1 (commit 990e2ea) scored 48 on parson and 23 on tinyexpr, with
the same accepted units as s55_run2 (180 calls, 84,097 output tokens, $0.014
per call). The string type again does not store the C length. By the rule, high
effort is not used.

**Type design prompt.** The type unit prompt said "Fields need not mirror the C
fields", which invites dropping the length. It now adds that no information may
be lost: a stored value the functions can return or depend on, such as an
explicit length, is kept unless the type always gives the same value. The
effort is pinned to medium in the Sonnet 5.5 configs (the CLI default could
change during a run). Rule set before the run (s55_types_run1, empty caches):
keep the new prompt if parson scores above 48 and tinyexpr at least 23;
otherwise restore the old one. The run is reported either way.

s55_types_run1 (commit 4b3a14a) scored **58** on parson and 23 on tinyexpr (153
calls, 56,107 output tokens, $0.014 per call): the new prompt is kept. The
string type stores the length again. The run accepts every unit bundle_run5
(Sonnet 4.6) did, plus `json_parse_string` and
`json_parse_string_with_comments`; against s55_run2 it gains 11 units and loses
`get_quoted_string` (1 of 1,048 inputs differs). One run, on the library that
prompted the change; Sonnet 4.6 was not rerun with the new prompt, so 58 against
56 does not rank the models.

## Checks before the freeze (development data, 2026-12-24)

The other eight development libraries on the current code (s55_rest_run1,
commit 804d5aa) stopped at tiny-AES-c, the seventh, and showed two faults:

- **A wrong acceptance.** A function whose `return` contained any comparison
  was planned as `bool`. parson's `json_value_get_boolean` returns -1, 0 or 1;
  as a `bool`, -1 and 1 both compare as true, so a translation that loses the
  -1 was accepted. **One accepted unit in each of bundle_run5 and
  s55_types_run1 is wrong: their parson counts should read 55 and 57**; the
  earlier runs that accepted this unit are one too high as well. A function is
  now `bool` only if every returned value is a comparison, a logical operator,
  a ctype predicate, 0 or 1. This changes eight functions in the ten libraries
  (`sdscmp`, microtar's `file_*`, `compare_prerelease`, `json_value_equals`
  become integers, `semver_is_valid` becomes `bool`). It is not behind a flag,
  so v2 is reproduced from its own frozen commit.
- **Harness memory.** Array fields of struct inputs were written as one C
  statement per element; with 1,000 cases, tiny-AES-c's harness was 27.6 MB
  and clang needed more than 8 GB. They are now one constant table per case
  (1.8 GB). Re-scoring cc_run2's tiny-AES-c crate gives identical results.

s55_dev_run2 (eight libraries) and s55_types_run2 (parson, tinyexpr) repeat the
runs with both fixes, replaying saved answers where the prompt is unchanged.

Results (commit b98461b, Sonnet 5.5; one run each; December is cc_run2, Sonnet
4.6 on older code, so the columns do not isolate the model):

| Library | cc_run2 | s55_dev_run2 |
|---|---|---|
| argparse | 2 | 2 |
| json-parser | 1 | 1 |
| microtar | 2 | 2 |
| printf | 3 | 3 |
| sds | 4 | 4 |
| semver | 24 | 27 |
| tiny-AES-c | 9 | 10 |
| tiny-regex-c | 9 | 8 |
| Total | 54 | 57 |

**s55_types_run2 scored 47 on parson** (57 corrected in s55_types_run1) and 23
on tinyexpr (replayed). The bool fix changed two signatures in the type prompt, so
parson's types were designed afresh, and the new design again keeps strings
without the C length although the prompt asks for it. Against s55_types_run1's
58, 11 units are lost to the length error (one of them is the wrongly accepted
`json_value_get_boolean`, now `i32` and correct in itself), 2 to
`json_object_get_boolean` returning 0 instead of -1 for a missing name (a real
translation error), and 2 are gained (`json_value_get_array`,
`json_array_get_wrapping_value`).

So the prompt change is not a reliable fix: the old prompt gave 47, 48 and 48,
the new one 57 and 47. The type design is a single model answer, checked only
by compiling, and every handle unit depends on it; parson's score therefore
moves by about 10 units with that one answer. The score to report for the
current code is the pair, not 57.

**C2Rust check** (commit a56e58a). On the host, C2Rust 0.22.1 crashes on the
glibc headers, and the `c2rust_only` row still says `completed`. The pinned
image (`docker/c2rust`) was no longer on the machine and was rebuilt; its ID
differs from the one in the v2 freeze. With it, all eight libraries of
s55_dev_run2 transpile and six compile. printf and sds do not: C2Rust emits
`core::ffi::VaListImpl`, which the image's nightly-2026-03-01 no longer has,
and sds also takes references to packed fields. The recorded reason ("requires
nightly feature gates") is wrong for both.

Fixed the same day: a `c2rust_only` row is `failed`, with the reason, when
C2Rust does not finish, and the two wrong reasons are corrected. The image
(`safemap-c2rust:0.22.1-llvm14-v3`) now has `nightly-2023-04-15`, the toolchain
C2Rust 0.22.1 names for its own output. All ten development libraries
transpile and nine compile; sds fails on references to packed fields (E0793).

**v2 is not affected by the bool fault.** Of the 504 units accepted in the
saved v2 runs (C2Rust excluded), 93 return `bool` and all satisfy the
corrected rule; the eight functions planned wrongly were never accepted.

**Corpus layout** (found by listing the held-out files; SafeMAP was not run on
them). Three faults, all fixed before the freeze:

- A directory named `list.c` was taken for a C file, which added the whole
  corpus as a 21st library. A library is now a direct subdirectory of the
  corpus; before, the folder holding the `.c` file gave the name (`src`).
- Headers outside the `.c` file's directory were not found (cargs, hashmap,
  libdefer) or shown to the model. Header directories are now passed to
  analysis, C2Rust and the harness, as in the corpus screen.
- `list.c` and `progress.h` are not valid Cargo package names. Only SafeMAP's
  unit engine cleaned the name, so the direct LLM, the agent and C2Rust would
  have scored 0 there. All configurations now share `crate_name`.

Trial on two development libraries with that layout (semver as `semver.c/src`
and `semver.c/include`, and microtar), one run each, Sonnet 5.5: SafeMAP, the
direct LLM and the agent baseline each accept 28 of 33 on semver and 2 of 25
on microtar; C2Rust compiles both.

**Baselines on parson and tinyexpr** (commit 66915bf, Sonnet 5.5, medium
effort, one run each, same acceptance check):

| Configuration | parson (138) | tinyexpr (37) | Model calls | Output tokens |
|---|---|---|---|---|
| SafeMAP, s55_types_run1 / run2 | 57 (corrected) / 47 | 23 / 23 (replayed) | 153 / 176 | 56,107 / 67,346 |
| Direct LLM, s55_direct_dev | 67 | 24 | 2 | 61,353 |
| Agent baseline, s55_agent_dev | 70 | 20 | 2 | 53,059 |

**On parson both baselines accept more units than either SafeMAP run**; on
tinyexpr the three are close. Both baselines receive SafeMAP's planned
signatures and types in their prompt, so this compares ways of generating the
bodies, not the use of SafeMAP's analysis against none. The freeze is on hold.

**Baseline scoring faults** (found in step 0 of the draft-then-repair design,
`docs/superpowers/specs/2026-12-24-draft-then-repair-design.md`). The first
step 0 runs (s55_*_dev, layout_*, step0_*, d0b28d4 and before) gave 146
accepted and 32 repairable units for the direct LLM and 150 and 23 for the
agent, but most "repairable" units were refused by our own faults, all of them
against the baselines:

- A signature was compared as text: `mut a`, `_c`, `<'a>` or a trailing comma
  counted as a different interface. Every configuration now uses
  `call_interface` (name, parameter types, return type).
- The prompt listed only the first function of a recursive group, but scoring
  required all of them. All planned members are now listed.
- A parameter named `self` was planned as `r#self`, which is not valid Rust, so
  argparse could not compile for the direct LLM. It is now `self_`.
- The agent was told both to return the file and to write it to `src/lib.rs`;
  on json-parser it returned it and was scored as empty. The prompt is now
  unambiguous, and a file returned in the reply is used.

These counts are therefore void and step 0 is repeated from empty caches.

Repeated with the faults fixed (commit 93072f3, base2_*, one run each, empty
caches), ten development libraries, accepted / repairable units:

| | parson | tinyexpr | semver | other seven | Total |
|---|---|---|---|---|---|
| Direct LLM | 47 / 28 | 24 / 2 | 27 / 2 | 34 / 2 | 132 / 34 (26%) |
| Agent | 66 / 8 | 22 / 4 | 28 / 1 | 34 / 2 | 150 / 15 (10%) |

The unit engine's two totals are 137 and 127 (one run of eight libraries plus
57 or 47 on parson and 23 on tinyexpr). The direct LLM's 47 on parson loses the
C string length, as the unit engine did, so its 67 was a lucky draw as much as
its 47 an unlucky one. Step 0 passes its rule (at least 10% for the direct LLM).

**Draft, then repair** (modes `draft_repair` and the control `best_of_drafts`)
is implemented as designed; the unit engine is unchanged.

First real repair (semver, smoke2): 27, then 27, then 29 units after two repairs.
The harness now runs the test programs of different functions four at a time,
each in its own directory. All 60 stored verdicts of semver and tinyexpr came
out identical.

**Step 2** (step2_*, commit f01b43b, 2026-12-24; Sonnet 5.5, medium effort, empty
caches, three runs of each, two configurations at a time). Accepted units:

| | parson | tinyexpr | semver | tiny-regex-c | other six | Totals | Mean | Calls per run |
|---|---|---|---|---|---|---|---|---|
| Draft, then repair | 73, 73, 73 | 26, 26, 26 | 29, 29, 29 | 9, 9, 9 | 26 each | 163, 163, 163 | 163.0 | 16 |
| Best of four drafts | 71, 67, 67 | 24, 26, 26 | 28, 28, 28 | 8, 8, 8 | 26 each | 157, 155, 155 | 155.7 | 40 |
| Agent | 65, 68, 67 | 23, 21, 24 | 28, 29, 28 | 8, 8, 8 | 26 each | 150, 152, 153 | 151.7 | 10 sessions |
| Direct LLM | 47, 65, 68 | 24, 23, 24 | 28, 28, 26 | 8, 8, 8 | 26 each | 133, 150, 152 | 145.0 | 10 |

All three conditions of the pass mark hold: highest mean, lowest run (163) above
the highest run of the direct LLM (152) and the agent (153), and behind the
direct LLM on no library. Draft-then-repair is the held-out SafeMAP configuration.

Limits of this result: six of the ten libraries give every method the same
score, and parson supplies most of the difference. Draft-then-repair leaves only
one testable unit failing (tiny-regex-c, in all three runs), so these libraries
cannot separate it from anything better. SafeMAP's tests and planned interfaces
were developed on them, and all four methods get those interfaces. One
usage-limit stop, 19:53 to 21:24, during the agent's second run; no run was
dropped or repeated.

Found while preparing the freeze: `function_spans` missed functions with an array
type in the signature (`&[u8; 16]`), so a Clippy error inside one would have
failed the whole crate. Fixed. All 288 crates of step 2 (final and drafts) were
checked again with Clippy: every one of the 82 error lines belongs to the same
function as before, so no verdict changes and the runs were not repeated.
The mutation script now handles whole-library runs (`--config`) and leaves
comments alone.

## Evaluating v3

The ten v2 held-out libraries are development data. The v3 held-out corpus
(20 libraries from the clib registry, one per owner, seeded draw) is selected
by `research/V3_EVALUATION_PROTOCOL.md` and frozen in
`research/v3_heldout_corpus_manifest.json`; it is sealed with the
implementation freeze, before any SafeMAP execution on it. Use
`research/v3_development.yaml` for development runs.

## Not done yet

- parson's value graph: parse functions, the parser group's `&mut &str`
  cursor in sequences, array functions no sequence exercises. Deep copies,
  nested borrows and file I/O stay refused.
- Callbacks stored in struct fields (microtar's `tar->read`, argparse).
- Structs with pointer fields (tinyexpr's `state`: a `const char *` cursor).
- Mutable `char *` buffers without a length (`&mut String`); sds strings keep a
  header before the pointer and must stay excluded.
- Pointer-to-pointer outputs (`const char **end`).
- Mutable global state that is written (6 units).
