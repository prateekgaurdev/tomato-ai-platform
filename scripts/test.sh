#!/usr/bin/env bash
# Run the whole suite in parallel groups. Each group has its own database, Redis DB, ports and processes.
# Usage: scripts/test.sh [group ...]     default: every group
cd "$(dirname "$0")/.." || exit 1
declare -A G=(
  [1]="tests/integration/test_skeleton.py tests/integration/test_hooks_off.py"
  [2]="tests/integration/test_budget.py tests/contract"
  [3]="tests/unit tests/integration/test_guardrails.py"
  [4]="tests/integration/test_cache.py"
  [5]="tests/integration/test_ledger.py tests/integration/test_agent.py tests/integration/test_shadow.py"
  [6]="tests/integration/test_control.py tests/integration/test_mcp.py"
  [7]="tests/integration/test_prompts_ab.py tests/integration/test_evals.py"
  [8]="tests/integration/test_lab.py"
  [9]="tests/integration/test_traces.py"
  [10]="tests/integration/test_resilience.py"
)
mkdir -p test-results; pids=(); groups=("${@:-}"); [ -z "$1" ] && groups=(1 2 3 4 5 6 7 8 9 10)
for g in "${groups[@]}"; do
  files=(); for f in ${G[$g]}; do [ -e "$f" ] && files+=("$f"); done
  [ ${#files[@]} -eq 0 ] && continue
  TEST_SLOT=$g uv run --no-sync pytest "${files[@]}" -q > "test-results/group$g.txt" 2>&1 & pids+=("$g:$!")
done
bad=0
for x in "${pids[@]}"; do
  wait "${x#*:}" || bad=1
  echo "group ${x%%:*}: $(tail -1 "test-results/group${x%%:*}.txt")"
  grep -E "^(FAILED|ERROR)" "test-results/group${x%%:*}.txt" | cut -c1-200
done
exit $bad
