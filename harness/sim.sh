#!/bin/bash
# Live simulated-user tests on Modal.
#   bash ~/Documents/LiveX/sim.sh                         # all 117 scenarios (as-is, plus the fix on cut-ins)
#   bash ~/Documents/LiveX/sim.sh CHL-01,ADV-03           # just these
#   SETS=Safety bash ~/Documents/LiveX/sim.sh             # one set (Representative, Challenge, Adversarial, Safety, Regression)
#   REPEATS=3 bash ~/Documents/LiveX/sim.sh REP-06        # run each 3 times
#   bash ~/Documents/LiveX/sim.sh "" off                  # model as-is only
#   PROMPT_FILE=data/livex_prompt.txt bash ~/Documents/LiveX/sim.sh SAF-10,ADV-05 off   # use a system prompt from a file
set -e
cd "$(dirname "$0")"
export PATH="$HOME/.local/bin:$PATH"
IDS="${1:-}"
FIX="${2:-both}"
echo ">> Starting simulated-user run. Each scenario takes about 1 minute; results save after each set."
uvx --python 3.12 modal@latest run modal_app.py::sim --ids "$IDS" --fix "$FIX" --sets "${SETS:-}" --repeats "${REPEATS:-1}" --prompt-file "${PROMPT_FILE:-}"
