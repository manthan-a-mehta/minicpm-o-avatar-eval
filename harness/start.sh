#!/bin/bash
# One-time setup and launch for the MiniCPM-o demo on Modal.
# Run from Terminal:  bash ~/Documents/LiveX/start.sh
# Uses uv to get a recent Python and the latest Modal, so the Mac's own Python doesn't matter.
set -e
cd "$(dirname "$0")"

if ! command -v uv >/dev/null 2>&1 && [ ! -x "$HOME/.local/bin/uv" ]; then
  echo ">> Installing uv (a small Python tool manager)."
  curl -LsSf https://astral.sh/uv/install.sh | sh
fi
export PATH="$HOME/.local/bin:$PATH"

MODAL="uvx --python 3.12 modal@latest"
echo ">> Modal version: $($MODAL --version)"

if [ ! -f "$HOME/.modal.toml" ]; then
  echo ">> Signing this Mac in to Modal (a browser tab will open; click Approve)."
  $MODAL setup
fi

if [ ! -f .weights_done ]; then
  echo ">> Downloading model weights to Modal (about 19 GB, one time, 10-20 min)."
  $MODAL run modal_app.py::download_weights
  touch .weights_done
fi

echo ">> Starting the demo through a direct tunnel. Open the DEMO LINK printed below in Chrome."
echo ">> Wait for 'The demo is ready' (model loads in about 1 min). Ctrl-C stops the GPU; it also stops by itself after 2 hours."
$MODAL run modal_app.py::tunnel
