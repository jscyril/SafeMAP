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
