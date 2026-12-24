# SafeMAP v3 Evaluation Protocol

Status: corpus selected 2026-12-01. The protocol is sealed by the v3
implementation freeze, `research/implementation_freeze_v3.json`, which records
the hash of this file; until that record exists nothing is sealed. SafeMAP is
not executed on the v3 held-out corpus before then.

## Why a new experiment

The ten v2 held-out libraries informed the v3 changes
(`research/V3_CHANGES.md`) and are now development data. A v3 result is
reported only on a newly selected corpus. The editor's assessment of the v2
submission (Software Quality Journal, initial rejection) named the small set
of selected projects as a limit on generalizability; v3 therefore uses a
larger corpus drawn by a mechanical rule from a public registry.

## Held-out corpus (v3)

### Source

The clib package registry (`https://github.com/clibs/clib/wiki/Packages`),
wiki revision `7e34fda1ead4d270e237699f97c829ac65a9e243` (2026-07-19), which
lists 401 GitHub repositories of small C libraries. It was not chosen on the
basis of any SafeMAP output.

### Selection rule

The v2 selection rule, unchanged, applied by `scripts/screen_v3_corpus.py` to
every listed repository at its default-branch head on 2026-12-01:

1. Public Git repository, pinned to an immutable commit; OSI-approved license
   in a license file (as in the v2 screen, a license declared only in
   `package.json` does not count).
2. Production code is one `.c` file plus project headers (test, example,
   benchmark, dependency and documentation directories are not production
   code), compiling with `clang -c` against libc only.
3. 150-3,500 physical lines in the `.c` file.
4. Not part of any SafeMAP development or diagnostic set (`examples/`,
   `case_studies/`, `external_corpus/`, inih, cJSON, libcsv, the ten v2
   held-out libraries, rxi/map, rxi/log.c).
5. Not chosen on the basis of any SafeMAP output.

Then, to avoid one author's code dominating the corpus: **at most one library
per GitHub owner**, chosen and then sampled with `random.Random(20261201)`,
20 libraries in all.

Disclosed: the license-file requirement and the per-owner cap were decided
after the structural screen had been seen (55 and then 34 qualifying
repositories, 23 owners) and before any SafeMAP execution on any candidate.
No candidate's code was read in choosing them.

### Result

34 of 401 repositories qualify (23 owners); the full screen with each
rejection reason is `research/v3_corpus_screen.json`. The 20 drawn libraries,
with revisions and file hashes, are in `research/v3_heldout_corpus_manifest.json`
and copied to `external_corpus/v3_heldout/projects/`.

All function definitions in each production `.c` file are retained; there is
no function-level filtering.

## Runs

- Implementation, configuration and model are frozen before the first run;
  any later change is an amendment, disclosed and reported beside the sealed
  numbers.
- SafeMAP (`draft_repair`), the best-of-four control, the agent baseline and
  the direct LLM baseline are run three times each. Each is reported as the mean and the range, with
  every run's score, never as the best run. The number of runs is fixed here:
  no run is added, dropped or repeated because of its score, and a run that
  cannot be completed is disclosed.
  (Changed 2026-12-24, before the freeze and before any held-out run; the
  2026-12-20 rule was one run each of SafeMAP and the agent, because a run was
  expected to take days. Sonnet 5.5 runs are much shorter, and on development
  data the same prompt wording gave parson 57 and 47 accepted units, see
  `research/V3_CHANGES.md`.)
- SafeMAP's configuration is draft-then-repair: one whole-library draft with
  the direct LLM's prompt, then at most three whole-file repairs from the
  results of SafeMAP's behaviour tests on inputs that differ from the
  acceptance inputs; at most four model calls per library
  (`docs/superpowers/specs/2026-12-24-draft-then-repair-design.md`). The control
  makes four independent drafts and keeps the one that passes most of the same
  tests, so it separates the value of repair from that of more calls and of
  choosing with the tests. (Changed 2026-12-24, before the freeze and before
  any held-out run: SafeMAP was the unit engine, `safemap_guided`, which the
  direct LLM and the agent beat on development data. The replacement met a
  pass mark fixed before its first run, `research/V3_CHANGES.md`. The unit
  engine is not run on the held-out corpus.)
- Every run starts with its own empty response cache (`SAFEMAP_LLM_CACHE`),
  used only to resume that same run after a usage-limit stop; no answer is
  shared between runs or configurations, and a request repeated within a run
  (the control's four drafts) is asked again. The agent baseline is never cached.
  (Changed 2026-12-23, before the freeze; the 2026-12-20 rule was no cache,
  under which every stop restarts the current library from zero.)
- C2Rust runs in the pinned image (`docker/c2rust`, image ID recorded per
  run); its output is compiled with `nightly-2023-04-15`, the toolchain that
  C2Rust 0.22.1 itself names for its output (v2 used `nightly-2026-03-01`).
  A failure caused by our setup is fixed, rerun and disclosed. A library that
  C2Rust cannot translate in that image counts as a failure with its reason
  and is never left out: the numbers translated and compiled are reported out
  of 20, and code measurements over the translated libraries, with their
  number. (Decided 2026-12-24, before the freeze.)
- The v2 held-out libraries are reported only as development data.

Configurations (decided 2026-12-04 and, for SafeMAP and the control, 2026-12-24, before any SafeMAP execution on the
held-out corpus), all with Claude Sonnet 5.5 (`claude-sonnet-5-5`; changed from Sonnet 4.6
on 2026-12-24, before the freeze, see `research/V3_CHANGES.md`) at medium
reasoning effort through
the Claude Code CLI, the version recorded per run:

| Configuration | Config file | Mode |
|---|---|---|
| SafeMAP | `research/v3_heldout.yaml` | `draft_repair` |
| Best of four drafts (control) | `research/v3_heldout.yaml` | `best_of_drafts` |
| Direct LLM (no tools) | `research/v3_heldout.yaml` | `llm_only` |
| Agent baseline (file and shell tools) | `research/v3_heldout_agent.yaml` | `llm_only` |
| C2Rust | `research/v3_heldout.yaml` | `c2rust_only` (deterministic, run once) |

Order: freeze; generate the LLM-written inputs once
(`scripts/generate_llm_inputs.py research/v3_heldout.yaml
research/v3_heldout_llm_inputs.json`) and record their hash; C2Rust; then
three rounds, each one run of every LLM configuration, two at a time (SafeMAP
then the direct LLM beside the control then the agent). Every configuration is scored by the same per-unit
acceptance check with the same frozen inputs. The runs are started with
`scripts/run_v3_heldout.sh`, which refuses to start if the code, configurations
or corpus differ from the frozen commit. Raw outputs go to
`SafeMAP_versions/v3/raw_runs/heldout_*`.

## What is compared

The outcome is the number of accepted units over the 20 libraries in one run.
SafeMAP is said to outperform a baseline only if its mean over the three runs
is higher and its lowest run is above that baseline's highest run; if only the
mean is higher, it is reported as a higher mean with overlapping runs, and
otherwise as no improvement. The same rule applies to the control. Results are
also given per library, with the number of libraries on which SafeMAP's mean is
higher, equal and lower, since one large library can dominate the total. Model calls and
tokens are reported for every configuration.

All LLM configurations get the interfaces SafeMAP plans, so the comparison
measures the drafting and repair, not the planning of interfaces.

## Behavioral validation reported per accepted unit

- defined inputs matched, undefined-behavior inputs excluded;
- SanitizerCoverage edge coverage of the C function, for the seeded random
  inputs alone and with coverage-guided inputs added;
- the number of frozen LLM-written inputs (`llm_cases`), generated before any
  translation and kept only where they reach a new edge;
- whether the unit is weakly validated (edge coverage below 80%); such units
  are counted as accepted and reported separately;
- a mutation analysis of every unit accepted in the first SafeMAP run
  (`scripts/harness_mutation_check.py`), with every surviving mutant classified
  by hand as equivalent or an input gap. Mutants are made in the bodies of the
  units' public functions, not in private helpers they call. (Limited to run 1 on 2026-12-24,
  before any held-out run, because of the manual work.)

## Amendments after the freeze

The original record, `research/implementation_freeze_v3.json` (commit 4d54ee7,
sealed and pushed 2026-12-25 01:33), is kept unchanged.

**Amendment 1** (2026-12-25, during the generation of the LLM-written inputs,
before any library was translated by any configuration and before any score
existed). `research/implementation_freeze_v3_amendment1.json` seals the amended
code, which every run uses.

- Fault: the evaluation was killed twice for lack of memory at `serial`. Its
  write loop retries for ever on an invalid descriptor and prints an error each
  time; the harness kept all of a test program's output in memory until the
  120 s timeout. Every configuration is scored by the same harness.
- Fix (`safemap/process.py`): of each output stream the first 64 MB and the last
  1 MB are kept. Timeouts and verdict rules are unchanged. 70 stored verdicts
  (semver, tinyexpr, printf) came out identical.
- `scripts/run_v3_heldout.sh`: the LLM-written inputs go to a partial file until
  they are complete, since a restart would have taken a partial file for the
  whole; the script checks the code against the amended record. The inputs
  already generated for libraries before `serial` are kept.
- To find the fault, the input-generation step alone, without a model, was run
  on `serial`, `sgp4`, `threadpool` and `zabuffer`, and part of `serial`'s C
  source was read. Nothing was changed for the sake of any score.
