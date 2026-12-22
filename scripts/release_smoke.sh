#!/usr/bin/env bash
# Run outside the checkout so imports must resolve to the installed wheel.
set -euo pipefail
root=$PWD
export PATH="$1/bin:$PATH" NOESIS_PLANNER=meta NOESIS_GOVERNANCE_MODE=enforce NOESIS_GOVERNANCE_PAUSE_ON_VETO=false
cd "$(mktemp -d)"
export NOESIS_RUNS_DIR="$PWD/runs" NOESIS_LEARN_HOME="$PWD/state"
python -I - "$2" <<'PY'
from importlib.metadata import version
import sys
import noesis
from noesis import approvals
from noesis.direction import DirectionSnapshot, DirectionStep

assert version("noesis-core") == sys.argv[1]
assert noesis.__version__ == "v" + sys.argv[1]
assert callable(approvals.prepare_subprocess) and DirectionSnapshot and DirectionStep
PY
noesis version --json | jq -e --arg version "v$2" '.core == $version'
folder=$(noesis run Hello --json | jq -er '.episode_dir')
jq -es 'any(.[]; .phase == "governance" and .payload.decision != null)' "$folder/events.jsonl"
noesis view "$folder" --fail-on-invalid --json | jq -e '.dashboard.validation_issues == []'
noesis artifacts verify "$folder" --strict --json | jq -e '.status == "ok"'
cp -R "$folder" malformed
jq -c 'if .phase == "governance" then del(.payload.decision) else . end' \
  "$folder/events.jsonl" > malformed/events.jsonl
rc=0
noesis view malformed --fail-on-invalid > result.txt 2>&1 || rc=$?
test "$rc" = 1
grep -F "schema:governance" result.txt | grep -F "'decision' is a required property"
python -I "$root/tests/integration/test_cli_compat.py" -v
