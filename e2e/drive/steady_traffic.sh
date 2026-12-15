#!/bin/zsh
# Steady background traffic: BATCHES batches of SESSIONS sessions, one batch every INTERVAL
# seconds (defaults: 150 x 5 every 120s = 5 hours). Batches overlap if one runs long.
# Output goes to traffic-run/ (git-ignored): progress.log, b<NNN>.log, manifest-b<NNN>.json.
# Usage: nohup e2e/drive/steady_traffic.sh > /dev/null 2>&1 &
BATCHES=${BATCHES:-150} SESSIONS=${SESSIONS:-5} INTERVAL=${INTERVAL:-120} TURNS=${TURNS:-3}
cd "$(dirname $0)/../.." || exit 1
mkdir -p traffic-run
for i in $(seq -w 1 $BATCHES); do
  uv run python -m e2e.drive.activity --sessions $SESSIONS --turns $TURNS \
    --resource-manifest "${RESOURCE_MANIFEST:-.finres/finres-us-west-2.resources.json}" --concurrency $SESSIONS --primitives all --run-id "b$i" \
    --manifest "traffic-run/manifest-b$i.json" > "traffic-run/b$i.log" 2>&1 &
  echo "$(date -u +%FT%TZ) started batch $i" >> traffic-run/progress.log
  [ "$i" != "$BATCHES" ] && sleep $INTERVAL
done
wait
echo "$(date -u +%FT%TZ) done" >> traffic-run/progress.log
