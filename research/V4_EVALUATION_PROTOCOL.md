# SafeMAP v4 Evaluation Protocol

Status: the selection rule below was committed on 2026-12-25 before the search
result was fetched and before any candidate was downloaded. Only the number of
repositories each query returns had been looked at. SafeMAP is not run on the
corpus before the v4 freeze. Whatever is not stated here follows
`research/V3_EVALUATION_PROTOCOL.md`.

## Why a new corpus and a new source

The 20 v3 held-out libraries informed the v4 changes (`research/V4_CHANGES.md`)
and are development data. The v3 source, the clib registry, has qualifying
libraries of only three owners left.

## Held-out corpus (v4)

Source: GitHub repository search,
`library in:description language:C size:<=20000 fork:false archived:false created:<2026-12-01`,
with 20 to 5,000 stars, in six star ranges of fewer than 1,000 results each.

All names found are sorted, shuffled with `random.Random(20261225)` and screened
in that order (`scripts/screen_v4_corpus.py`). The first 30 that qualify are the
corpus, at most one per owner. A repository qualifies if:

1. it can be cloned and has a license file recognised by the v3 rule;
2. its production code is one `.c` file (tests, examples, benchmarks,
   dependencies and documentation excluded, as in v3) of 150-3,500 lines that
   compiles with `clang -c` against libc only;
3. new in v4: that file defines no `main`, and the project has a header, because
   GitHub, unlike clib, also returns programs;
4. neither its owner nor its library's name is in any earlier SafeMAP corpus or
   already drawn.

No library is added, dropped or replaced after the draw because of its content or
of any result. All function definitions in the production file are kept.

## Gate on development data

Before the freeze, SafeMAP, best of four drafts, the agent and the direct LLM are
run three times each on the 20 former v3 held-out libraries with
`research/v4_development.yaml` and `research/v4_development_agent.yaml`. The
corpus is used only if SafeMAP's mean is higher than, and its lowest run is above
the highest run of, each of the three baselines. Fixed before any v4 run.

## Result of the draw (2026-12-25)

3,975 names found; 641 screened until 30 qualified
(`research/v4_corpus_screen.json`, reasons included). The libraries, revisions
and file hashes are in `research/v4_heldout_corpus_manifest.json`, the files in
`external_corpus/v4_heldout/projects/`. The production files total 26,404 lines.

- The license check of the screen looks for "MIT" anywhere, also inside "limited",
  so its labels are unreliable. The license files of all 30 were read by pattern
  afterwards: all are open source, and the manifest has the corrected labels. The
  v3 manifest calls five libraries MIT that are not: makeheaders, mt19937ar,
  threadpool and LuaAutoC are BSD, exceptions4c is Apache-2.0.
- Two headers of BSEC-Arduino-library that are under a proprietary license, and
  that its production file does not include, were left out of the copy.
- Some repositories qualify through a file that comes from another project (for
  example glad in shadertoolkit and picojpeg in JPEGDecoder). The rule allows it.
- Only license files, file names and include lines were read, and the opening
  license comments of BSEC-Arduino-library. No function was read.

## Gate incident, 2026-12-25: full disk

Test programs that call `abort()` left 102,000 crash dumps (18.8 GB), which
filled the disk at about 19:40, late in round 2. Handled before any gate score
was looked at:

- The dumps were deleted and the gate script now turns them off (`ulimit -c 0`).
  The evaluated code, configurations and inputs are unchanged.
- Round 3 (SafeMAP and best of four, 2-3 libraries each) is started again with
  empty outputs and validation caches. The model answers already received are
  kept and reused, so nothing is drawn a second time.
- Agent run 2: the Rust test program of `sgp4` failed to compile with "No space
  left on device". Its last three libraries (`sgp4`, `threadpool`, `zabuffer`)
  are scored again from the same saved translations, without a model call.

## Gate result, 2026-12-26: passed

Functions accepted on the 20 development libraries (no held-out evidence):

| | Run 1 | Run 2 | Run 3 | Mean | Model calls per run |
|---|---|---|---|---|---|
| SafeMAP | 74 | 73 | 74 | 73.7 | 35 |
| Best of four drafts | 72 | 71 | 72 | 71.7 | 80 |
| Direct LLM | 71 | 72 | 72 | 71.7 | 19-20 |
| Agent | 68 | 69 | 70 | 69.0 | 20 |

SafeMAP's lowest run (73) is above every baseline's highest (72), so the rule is
met, by one function. Agent run 2 uses the scores made again after the full disk
(20 for `sgp4`; its results.csv says 0).

- The lead over the direct LLM and best of four is mostly two functions:
  `hashmap_hash_string_i` (accepted only in SafeMAP's runs, all three) and
  `okj_match` (only in SafeMAP runs 1 and 3).
- SafeMAP runs 1 and 3 accept all 74 functions that any of the runs accepts.
  Most functions nobody passes cannot be tested by the harness, so these
  libraries leave little room for a larger difference.
- Direct run 1 lost `serial` because the safety check found the word "unsafe" in
  a comment of the translation. That is a fault of the check, not unsafe code.
  Other runs pass one function there, so at best the run would be 72 and the
  rule would still be met. To be corrected before the freeze.

## Held-out runs (fixed before the freeze)

Nothing here depends on a held-out result; SafeMAP has not been run on the corpus.

- Changed after the gate: the check for forbidden constructs no longer looks in
  comments and string literals, in every configuration. Of 482 saved answers of
  the v3 held-out and gate runs none is rejected any more; compilation under
  `forbid(unsafe_code)` and the count of unsafe code still apply. The gate is
  not repeated: the change could only have added one function to direct run 1.
- Configurations: `research/v4_heldout.yaml` and `research/v4_heldout_agent.yaml`,
  equal to the gate's except the corpus and the LLM-written inputs. Model, effort
  and modes are those of v3: Claude Sonnet 5.5, medium.
- Order, started with `scripts/run_v4_heldout.sh`: freeze; LLM-written inputs once;
  C2Rust once; three rounds of SafeMAP, direct LLM, best of four drafts and agent.
- Outcome: functions accepted over the 30 libraries in one run. The v3 comparison
  rule applies unchanged: SafeMAP outperforms a baseline only if its mean is
  higher and its lowest run is above that baseline's highest run. Otherwise it is
  a higher mean with overlapping runs, or no improvement.
- Also reported whatever the outcome: every run's score, results per library
  (higher, equal, lower), model calls and tokens, how many functions the harness
  could test, coverage, and the mutation analysis of SafeMAP run 1.
- No run is added, dropped or repeated because of its score. A fault of our setup
  is fixed, disclosed and, where possible, scored again from the saved
  translations. Raw outputs: `SafeMAP_versions/v4/raw_runs/heldout_*`.

## Amendments after the freeze

The original record, `research/implementation_freeze_v4.json` (commit aa93d1d), is
kept unchanged.

**Amendment 1** (2026-12-26, while the LLM-written inputs were being generated,
before any library was translated and before any score existed).
`research/implementation_freeze_v4_amendment1.json` seals the amended code, which
every run uses.

- Fault: input generation hung at `coroutine` and filled the memory. A struct
  there holds `char stack[1024*1024]`, and the harness wrote out all of it for each
  of about 1,000 inputs. Every configuration is scored by the same harness.
- Fix (`safemap/validation/unit_harness.py`): a function with an argument that
  holds more than 4,096 fixed array elements is reported as not testable. In the
  20 development and 30 held-out libraries this concerns one function,
  `coroutine_running`; no other has an argument with even 256.
- Inputs already generated for the libraries before `coroutine` are kept.
- To find the fault, the C front end, planning and random input generation were
  run on the held-out libraries, without a model and without any translation. The
  numbers of functions planned for testing were seen, and part of `coroutine`'s C
  source was read. Nothing was changed for the sake of any score.
- License of `libMR`: its license file puts a BSD-3 text above an older one that
  does not allow copies to be passed on, its `COPYING` file repeats that, and the
  statement above that all 30 are open source is therefore not certain for it. It
  stays in the evaluation, because no library is dropped after the draw, but its
  source is not to be redistributed with the artifact; the manifest has its
  revision and file hashes.
