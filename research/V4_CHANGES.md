# v4 changes

Branch `v4`, from the v3 held-out results (`research/results/v3_heldout/README.md`).
The 20 v3 held-out libraries informed these changes and are now development data.
A v4 result is reported only on a newly selected corpus.

1. **Termination** (`unit_harness.py` `_run_rust`, also used for call sequences).
   A Rust `abort()` or `exit()` now counts as the same termination as a C
   `abort()`, `exit()` or failed assert; v3 accepted only a panic. The Rust test
   program is restarted at the next input, as the C one already was. A stack
   overflow, a failed allocation, any other signal and a timeout still count as
   no output.
2. **Repair selection** (`draft_repair.py`). v3 replaced the best file only if more
   units passed, so a file that did not compile was kept when its repair compiled
   but passed nothing, and later repairs were shown the old error. While nothing
   passes, a repair now replaces the file unless it stops compiling.
3. **Clippy** is not part of acceptance (`run_clippy: false` in
   `research/v4_development*.yaml`). A unit is accepted if the crate compiles, has
   no unsafe code and the unit behaves like the C. In v3 one lint outside any
   function, such as pi written as a literal, rejected a whole library.

Changes 1 and 3 apply to every configuration and helped only the baselines on the
v3 held-out scores; change 2 affects SafeMAP alone.

`scripts/rescore_whole_library.py` scores a stored crate again, without a model.

4. **Memory** (`unit_harness.py` `_rust_unit`). Each test input is its own Rust
   function instead of an arm of one large function: compiling the test program of
   `sgp4` peaks at 1.8 GB instead of 7.7 GB. The inputs are the same.
