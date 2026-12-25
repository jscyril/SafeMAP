# v3 held-out results (2026-12-25)

20 libraries, 436 functions, 229 units marked eligible. Code: commit 768cb9c
(`research/implementation_freeze_v3_amendment1.json`). Protocol and comparison
rule: `research/V3_EVALUATION_PROTOCOL.md`. Model: Claude Sonnet 5.5, medium effort.

## Primary result (rule fixed before the run)

Accepted units over the 20 libraries:

| Configuration | Run 1 | Run 2 | Run 3 | Mean | Model calls | Input tokens (mean) | Output tokens (mean) |
|---|---|---|---|---|---|---|---|
| SafeMAP | 74 | 75 | 54 | 67.7 | 33, 34, 37 | 685,752 | 176,855 |
| Best of four drafts | 66 | 63 | 66 | 65.0 | 80 each | 1,232,150 | 343,111 |
| Agent | 63 | 63 | 63 | 63.0 | 20 each | 1,072,924 | 76,962 |
| Direct LLM | 66 | 44 | 45 | 51.7 | 20 each | 308,179 | 85,300 |
| C2Rust | 0 | | | 0 | 0 | 0 | 0 |

SafeMAP's lowest run (54) is not above the highest run of any LLM baseline. By
the rule this is a **higher mean with overlapping runs** against all three, not
"outperforms".

Libraries where SafeMAP's mean is higher / equal / lower: best of four 5/14/1,
agent 6/13/1, direct LLM 6/14/0. The lower one is `sgp4`.

C2Rust transpiled 19 of 20 libraries and all 19 compile; it panicked internally
on LuaAutoC. No unit is accepted because acceptance requires safe Rust, which
C2Rust does not aim to produce.

## The lead over best-of-four and the agent is a scoring artifact

`exceptions4c`: SafeMAP 8 units, every baseline 2, in all runs. The C function
`panic` calls `abort()`, and five more functions reach it on every test input.
The harness maps a C abort to `PANIC` and accepts only a Rust `panic!`. All nine
baseline runs wrote `std::process::abort()`, a faithful translation, and were
rejected. The shared prompt does not state the convention; SafeMAP's repair
feedback does ("PANIC means the C program aborted").

Check (`abort_check/`, made after seeing the results): in copies of the nine
baseline crates only `std::process::abort()` was replaced by a panic, and
`exceptions4c` rescored with the same inputs. All nine then get the same 8 units.

| Configuration | Run 1 | Run 2 | Run 3 | Mean |
|---|---|---|---|---|
| Best of four drafts | 72 | 69 | 72 | 71.0 |
| Agent | 69 | 69 | 69 | 69.0 |
| SafeMAP (unchanged) | 74 | 75 | 54 | 67.7 |
| Direct LLM | 72 | 50 | 51 | 57.7 |

So the results do **not** support a claim that SafeMAP translates more units
than best-of-four or the agent. No other library has a unit rejected this way.

## `sgp4` and the Clippy rule

A Clippy error outside any function rejects the whole crate, the same for every
configuration. `clippy::approx_constant` rejects pi written as a literal.

- Direct LLM, runs 2 and 3: 0 units, against 20 in run 1. This is the only error in
  either crate; how many units would have passed without it was not measured.
- SafeMAP, run 3: 0 instead of 20. The first draft had a compile error (E0689).
  The repairs fixed it but had the pi error. A repair replaces the best file only
  if more units pass, and 0 is not more than 0, so the broken draft was kept and
  every repair was shown the old error. This is a design flaw, not a setup fault:
  it was not fixed or rerun, and a fix needs a new held-out corpus.

After the fact, without `sgp4` (not a planned comparison): SafeMAP 54/55/54,
best of four 46/43/46, direct 46/44/45, agent 43/43/43. With `exceptions4c`
also corrected: 54/55/54, 52/49/52, 52/50/51, 49/49/49.

## Strength of the accepted units (SafeMAP run 1)

Of 74 accepted units, 5 are weakly validated, 1 has no observable output, and
12 have no edge coverage measured. Under every
LLM configuration 195 of the 436 are counted as "requires manual refactor".

Mutation analysis (`mutation_run1/`): 257 mutants, 3 did not compile, 215 of 254
killed (84.6%). 19 of the 74 units have no usable mutant, so nothing is known
about them. The 39 survivors, classified by reading the code (one reader,
Claude; not confirmed by running a distinguishing input):

- 3 equivalent: `prepare_value` (a buffer capacity), `okj_count_array_elements`
  `&&->||` (`seen` is always set below depth 1), `sgp4_validate_checksum` `9->10`
  (the computed checksum is at most 9).
- 36 input gaps: `exceptions4c` 11 (only the abort path is ever run),
  `sgp4` 10, `ok_json` 5, `color-sh` 3 (what is written to stdout is not
  compared), `geohash` 2, `hashmap` 2, `serial` 2 (no port opens), `cflag` 1.

## Deviations during the run

- Amendment 1 (output kept from test programs), before any translation: see the protocol.
- During round 2 (between 07:48 and 08:06) the run was stopped because the machine was low
  on memory. Best-of-four was at library 18 and the direct LLM at 17; both were
  resumed, redoing the interrupted library. The frozen script fails on runs that
  are already complete, so it was resumed with `heldout_resume.sh`, a copy with
  one added line that skips runs marked done. Translation and scoring code are
  the same. The stop is not the cause of any 0 above: each is a compiler or Clippy error
  in the generated code, and no killed process or timeout was found in the results.
- Results were looked at after rounds 1 and 2. Nothing was changed because of them.
