#!/bin/bash
# Replay the same turns of a village at several thinking budgets, one server start per budget.
# The server fixes --reasoning-budget when it starts, and a per-request setting is ignored.
#
#   scripts/budget-test.sh data/run1-flawed.db 6:hana,7:hana,... "800 1600 3200"
#
# Needs: the llama.cpp build with LFM3 support (see flake.nix), Qwen3.5-9B Q4_K_M in the
# Hugging Face cache, and about 7 GB of free memory. Takes about two hours for eleven turns.
set -u
DB=${1:?database}
TURNS=${2:?turns, e.g. 6:hana,10:joss}
BUDGETS=${3:-"800 1600 3200"}
SERVER=${LLAMA_SERVER:-/private/tmp/claude-501/llama-new/bin/llama-server}
MODEL=$(ls ~/.cache/huggingface/hub/models--unsloth--Qwen3.5-9B-GGUF/snapshots/*/Qwen3.5-9B-Q4_K_M.gguf)
LOG=${LOG:-/private/tmp/claude-501}
PORT=8200
EXTRA='{"temperature":1.0,"top_p":0.95,"top_k":20,"presence_penalty":1.5}'

cd "$(dirname "$0")/.." || exit 1
for B in $BUDGETS; do
  echo "=== budget $B: starting the server ($(date +%H:%M))"
  GGML_METAL_BF16_DISABLE=1 "$SERVER" -m "$MODEL" --host 127.0.0.1 --port $PORT -c 8192 -np 1 --jinja \
    --reasoning-budget "$B" --reasoning-budget-message $'\n\nI have thought enough. I will now give my answer.' \
    > "$LOG/llama-budget-$B.log" 2>&1 &
  PID=$!
  for _ in $(seq 1 60); do
    curl -s -m 2 "localhost:$PORT/health" | grep -q '"ok"' && break
    sleep 2
  done
  if ! curl -s -m 2 "localhost:$PORT/health" | grep -q '"ok"'; then
    echo "=== budget $B: the server did not come up"; kill $PID 2>/dev/null; continue
  fi
  echo "=== budget $B: server is up, replaying ($(date +%H:%M))"
  nix shell nixpkgs#python3 -c python replay.py run --db "$DB" --turns "$TURNS" --label "qwen35-9b-budget$B" \
    --base-url "http://127.0.0.1:$PORT" --think on --max-tokens $((B + 400)) --timeout 1500 \
    --extra "$EXTRA" --out "data/replay-budget-$B.json" 2>&1 | grep -v '^fetching'
  echo "=== budget $B: done ($(date +%H:%M))"
  kill $PID 2>/dev/null
  wait $PID 2>/dev/null
done
echo "=== ALL DONE ($(date +%H:%M))"
