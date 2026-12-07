#!/usr/bin/env bash
# Cost ablation on 2 episodes per task (24 episodes x 2 cameras), one arm at a time
# so OpenRouter's usage counter gives each arm's real spend.
#   source openrouter_env.sh first (needs AGENT_API_KEY); server on $BASE.
set -u
cd "$(dirname "$0")"
BASE=${BASE:-http://127.0.0.1:8097}
OUT=runs/ablation
mkdir -p "$OUT"
usage() { curl -s https://openrouter.ai/api/v1/key -H "Authorization: Bearer $AGENT_API_KEY" \
  | python3 -c "import sys,json;print(json.load(sys.stdin)['data']['usage'])"; }

arm() {  # name, index override JSON
  local name=$1 override=$2 u0 u1 t0
  u0=$(usage); t0=$(date +%s)
  AMBIENT_API_KEY=dev-token uv run --no-project --with httpx python run_eval.py --base-url "$BASE" \
    --run "$OUT/$name" --stages ingest,search,segments --episodes-per-task 2 --max-cost 3 \
    --index-override "$override" > "$OUT/$name.log" 2>&1
  u1=$(usage)
  python3 score.py "$OUT/$name/predictions.json" >> "$OUT/$name.log" 2>&1
  echo "$name openrouter_usd=$(python3 -c "print(round($u1-$u0,4))") wall_s=$(( $(date +%s) - t0 ))" | tee -a "$OUT/summary.txt"
}

for spec in "${@}"; do arm "${spec%%=*}" "${spec#*=}"; done
