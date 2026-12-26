#!/usr/bin/env bash
# v4 held-out evaluation, after the freeze record is committed.
# Order per research/V4_EVALUATION_PROTOCOL.md: LLM-written inputs once, C2Rust
# once, then three rounds of the four LLM configurations, two at a time.
# Safe to stop and start again: finished libraries are kept.
set -e
ulimit -c 0  # no crash dumps from deliberate aborts
cd /mnt/data/college/research/SafeMAP
F=research/implementation_freeze_v4_amendment1.json  # the freeze plus the amendments in the protocol
test -f $F
test -z "$(git status --porcelain --untracked-files=no)"
frozen=$(python -c "import json; print(json.load(open('$F'))['git_commit'])")
git diff --quiet "$frozen" -- safemap scripts docker external_corpus/v4_heldout research/v4_heldout.yaml \
  research/v4_heldout_agent.yaml research/v4_heldout_corpus_manifest.json research/V4_EVALUATION_PROTOCOL.md
test -z "${SAFEMAP_MODEL:-}${SAFEMAP_BASE_URL:-}"
# C2Rust crashes on this machine's glibc headers; use the pinned image (README).
export SAFEMAP_C2RUST_DOCKER_IMAGE=safemap-c2rust:0.22.1-llvm14-v3
docker image inspect $SAFEMAP_C2RUST_DOCKER_IMAGE > /dev/null
R=../SafeMAP_versions/v4/raw_runs; U=scripts/run_until_done.sh; C=external_corpus/v4_heldout/projects
B="python -m safemap.cli benchmark --benchmarks $C"
run() {  # name, then benchmark arguments: every run has its own caches, only to resume itself
  if grep -q '^=== done' $R/$1.log 2>/dev/null; then return 0; fi
  SAFEMAP_LLM_CACHE=$R/$1_llm_cache SAFEMAP_VALIDATION_CACHE=$R/$1_validation_cache \
  $U $R/$1.log -- $B "${@:2}" --output $R/$1/results.csv
}
if [ ! -f research/v4_heldout_llm_inputs.json ]; then
  # /tmp is in memory on this machine.
  TMPDIR=/var/tmp SAFEMAP_LLM_CACHE=$R/heldout_inputs_llm_cache $U $R/heldout_inputs.log -- python scripts/generate_llm_inputs.py research/v4_heldout.yaml research/v4_heldout_llm_inputs.partial.json $C
  mv research/v4_heldout_llm_inputs.partial.json research/v4_heldout_llm_inputs.json  # only once complete
  sha256sum research/v4_heldout_llm_inputs.json >> $R/heldout_inputs.log
fi
run heldout_c2rust --config research/v4_heldout.yaml --mode c2rust_only
for k in 1 2 3; do
  { run heldout_safemap_run$k --config research/v4_heldout.yaml --mode draft_repair
    run heldout_direct_run$k --config research/v4_heldout.yaml --mode llm_only; } & a=$!
  { run heldout_best4_run$k --config research/v4_heldout.yaml --mode best_of_drafts
    run heldout_agent_run$k --config research/v4_heldout_agent.yaml --mode llm_only; } & b=$!
  wait $a; wait $b
done
