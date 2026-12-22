#!/bin/bash
# Load test: how many people can talk to the avatar at once on one GPU, how fast, and at what cost.
#   bash ~/Documents/LiveX/loadtest.sh                          # L40S with 1 model copy, H100 with 2
#   GPUS="L40S:1,H100:2,H200:4" bash ~/Documents/LiveX/loadtest.sh
#   USERS="1,2,3,4" GPUS="H200:4" bash ~/Documents/LiveX/loadtest.sh
#   GPUS="L40S:s4" USERS="1,2,3,4" bash ~/Documents/LiveX/loadtest.sh   # ONE model copy shared by up to 4 users
set -e
cd "$(dirname "$0")/../harness"
export PATH="$HOME/.local/bin:$PATH"
echo ">> Load test on ${GPUS:-L40S:1,H100:2}. Each GPU: ~2 min to load each model copy, then ~1.5 min per load level."
uvx --python 3.12 modal@latest run modal_app.py::load --gpus "${GPUS:-L40S:1,H100:2}" --users "${USERS:-}"
