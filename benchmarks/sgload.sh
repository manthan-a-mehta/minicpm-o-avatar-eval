#!/bin/bash
# Load test on SGLang-Omni, a serving engine that batches many full-duplex MiniCPM-o conversations on one GPU.
#   bash ~/Documents/LiveX/sgload.sh                                          # H100, 1, 2, 4 and 8 users at once
#   USERS="16,24,32" MAX=32 REPEAT=3 STAGGER=0.1 bash ~/Documents/LiveX/sgload.sh   # long run, everyone on together
#   MPS=off bash ~/Documents/LiveX/sgload.sh                                  # if the server won't start
# REPEAT: how many times each user asks the 5 questions (1 = about 2.5 min). STAGGER: seconds between users joining.
set -e
cd "$(dirname "$0")/../harness"
export PATH="$HOME/.local/bin:$PATH"
echo ">> SGLang-Omni load test on ${GPU:-H100}: users ${USERS:-1,2,4,8}, max ${MAX:-8}, each asks the questions ${REPEAT:-1}x."
uvx --python 3.12 modal@latest run modal_app.py::sgload --users "${USERS:-1,2,4,8}" --max-sessions "${MAX:-8}" \
  --gpu "${GPU:-H100}" --mps "${MPS:-auto}" --repeat "${REPEAT:-1}" --stagger "${STAGGER:-0.7}"
