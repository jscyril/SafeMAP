#!/usr/bin/env bash
# v4 gate on development data (research/V4_EVALUATION_PROTOCOL.md): three rounds
# of the four LLM configurations, two at a time. Safe to stop and start again:
# finished runs are skipped and finished libraries are kept.
set -e
ulimit -c 0  # each deliberate abort() in a test program would leave a crash dump; 102,000 filled the disk
cd "$(dirname "$0")/.."
test -z "$(git status --porcelain --untracked-files=no)"
test -z "${SAFEMAP_MODEL:-}${SAFEMAP_BASE_URL:-}"
R=../SafeMAP_versions/v4/raw_runs; mkdir -p $R
# Every round must run the same code.
test -f $R/gate_commit || git rev-parse HEAD > $R/gate_commit
git diff --quiet "$(cat $R/gate_commit)" -- safemap external_corpus/v3_heldout research/v4_development.yaml \
  research/v4_development_agent.yaml research/v3_heldout_llm_inputs.json
run() {  # name, then benchmark arguments: every run has its own caches, only to resume itself
  if grep -q '^=== done' $R/$1.log 2>/dev/null; then return 0; fi
  SAFEMAP_LLM_CACHE=$R/$1_llm_cache SAFEMAP_VALIDATION_CACHE=$R/$1_validation_cache \
  scripts/run_until_done.sh $R/$1.log -- python -m safemap.cli benchmark \
    --benchmarks external_corpus/v3_heldout/projects "${@:2}" --output $R/$1/results.csv
}
for k in 1 2 3; do
  { run gate_safemap_run$k --config research/v4_development.yaml --mode draft_repair
    run gate_direct_run$k --config research/v4_development.yaml --mode llm_only; } & a=$!
  { run gate_best4_run$k --config research/v4_development.yaml --mode best_of_drafts
    run gate_agent_run$k --config research/v4_development_agent.yaml --mode llm_only; } & b=$!
  wait $a; wait $b
done
