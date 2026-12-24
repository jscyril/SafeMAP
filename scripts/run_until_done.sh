#!/usr/bin/env bash
# Rerun a benchmark command until it exits 0: a usage-limit stop leaves the
# finished (project, mode) rows checkpointed, so each rerun resumes.
# Usage: run_until_done.sh LOG -- command...
log=$1; shift 2
for attempt in $(seq 1 40); do
  echo "=== attempt $attempt $(date -Is) claude $(claude --version)" >> "$log"
  "$@" >> "$log" 2>&1 && { echo "=== done $(date -Is)" >> "$log"; exit 0; }
  echo "=== exit $? $(date -Is); waiting 30 min" >> "$log"
  sleep 1800
done
exit 1
