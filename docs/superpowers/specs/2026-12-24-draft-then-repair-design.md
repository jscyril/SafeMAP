# Draft first, then repair with SafeMAP's tests

Status: approved 2026-12-24, pass mark included. Step 0 comes before any code.

## Why

With Sonnet 5.5, one whole-library prompt does as well as or better than the
unit engine (`research/V3_CHANGES.md`): parson 67 (direct LLM) and 70 (agent)
against 57 and 47; tinyexpr 24 and 20 against 23; semver and microtar tie. The
unit engine fixes the types in one untested answer and then translates function
by function, so one bad type costs many functions.

What the baselines lack is a behaviour test. SafeMAP has one.

## How much can be gained

One direct LLM run each, by final status of the units:

| Library | Accepted | Repairable | Of these |
|---|---|---|---|
| parson | 67 | 14 | 6 wrong behaviour, 4 missing, 3 wrong signature, 1 harness build |
| tinyexpr | 24 | 3 | 2 Clippy, 1 missing |
| semver | 28 | 1 | wrong behaviour |
| microtar | 2 | 0 | |
| Total | 121 | 18 | at most +15% |

Other planned units (27 on parson) are not testable by our harness, whoever
translates them; a repair may make a few testable. The held-out libraries are
mostly small (14 of 20 under 550 lines), where ties are likely. **Repair can
therefore give a modest gain, not a large one.**

## Design

New option `translation.draft_first`; the unit engine stays as it is.

1. **Draft.** The direct LLM baseline's prompt, unchanged: one call, whole crate.
2. **Check.** Compile, signatures, Clippy, then the per-unit behaviour tests,
   on the feedback seed. Acceptance uses another seed, and its inputs and
   results are never shown to the model.
3. **Repair.** One prompt with the C sources, the current Rust file and every
   problem found: compiler errors, missing functions, signature differences,
   Clippy errors, and for wrong behaviour the inputs with the C and Rust
   outputs. The model returns the whole file, so it can also change a type.
4. **Keep or discard.** The new file replaces the old one only if more units
   pass the feedback tests. Stop after 3 repair rounds, or when nothing is
   repairable. At most 4 calls per library.
5. **Score** with the acceptance code the baselines use
   (`_direct_unit_acceptance`), unchanged.

Not included: per-function repair, several drafts, falling back to the unit
engine. Each can be added if results show a need.

## Is the comparison fair

- The draft is the direct baseline's prompt, so any difference comes from
  SafeMAP's tests and the extra calls.
- To separate those two, one control: **best of 4 drafts**, four independent
  direct LLM answers, keeping the one with most units passing the same feedback
  tests. If this does as well, repair adds nothing beyond more calls.
- The baselines already receive SafeMAP's planned signatures; the paper must
  say so.

## Plan and pass mark (fixed before any code)

**Step 0, no code.** Run the direct LLM and the agent once on the six
development libraries they have not been run on with Sonnet 5.5 (argparse,
json-parser, printf, sds, tiny-AES-c, tiny-regex-c), and count repairable units
over all ten. Continue only if they are at least 10% of the direct LLM's
accepted units. Otherwise go to the fallback.

**Step 1.** Implement, with tests, on development data only.

**Step 2.** Three fresh runs each, on all ten libraries, of: draft-then-repair,
direct LLM, agent, best of 4 drafts. Empty caches. It passes only if:

1. its mean total of accepted units is higher than the mean of each of the
   other three;
2. its lowest total is higher than the highest total of the direct LLM and of
   the agent;
3. on no library is its mean more than 1 unit below the direct LLM's.

All runs are reported. After the first of these runs only crashes and clear
bugs are fixed, and a fix restarts all three.

**Passes:** draft-then-repair becomes the held-out SafeMAP configuration, best
of 4 joins the protocol, and the freeze is prepared again.

**Fails, or stops at step 0:** no further tuning. The paper's claim moves to
SafeMAP's planned interfaces and behaviour tests, with a new baseline that does
not get SafeMAP's signatures, designed separately.

The held-out libraries stay untouched throughout.

## Risks

- The ten libraries are where the prompts were developed; a pass here does not
  promise a held-out win.
- Returning the whole file costs about 45,000 output tokens per round on
  parson, and a long file may come back damaged; step 4 discards it then.
- Feedback and acceptance inputs come from the same generators with different
  seeds, so fitting to the generator is possible. The mutation analysis and
  the frozen LLM-written inputs are the check on that.
