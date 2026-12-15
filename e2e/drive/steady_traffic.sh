#!/bin/zsh
# Drive traffic on a schedule: one batch every <interval_seconds> of the plan, start to
# start, each batch one `e2e.drive.activity` run. Batches overlap when one runs long.
#
#   e2e/drive/steady_traffic.sh --config <your deploy config> [--plan <plan.json>]
#                               [--name <run name> | --out <dir>] [--dry-run]
#
# --config  the file you passed to `deploy apply` (any name). Required. The driver reads
#           the region, resource manifest, span log group and auth from it.
# --plan    default config/traffic-plan.json.
# --name    run folder under .runs/ (git-ignored). Default traffic-<UTC timestamp>, so runs
#           never share a folder. It gets progress.log, plan-manifest.json, and one log
#           and run manifest per batch.
# --out     an explicit output directory instead of .runs/<name>.
# --dry-run expand the plan and dry-run one batch of each scenario; send nothing.
#
# Long runs: `caffeinate -i nohup e2e/drive/steady_traffic.sh --config ... >/dev/null 2>&1 &`
# The script prints the output folder first; `tail <folder>/progress.log` to follow it.
set -u
zmodload zsh/datetime   # EPOCHSECONDS
SCRIPT=${0:A}   # captured here: inside a function zsh's $0 is the function name
usage() { sed -n '2,18p' "$SCRIPT" | sed 's/^# \{0,1\}//'; exit 2; }

REPO_ROOT=${SCRIPT:h:h:h}
CONFIG="" PLAN="$REPO_ROOT/config/traffic-plan.json" OUT="" DRY_RUN=0
NAME="traffic-$(date -u +%Y%m%dT%H%M%SZ)"
while (( $# )); do
  case $1 in
    --config) CONFIG=${2:-}; shift 2 ;;
    --plan)   PLAN=${2:-};   shift 2 ;;
    --name)   NAME=${2:-};   shift 2 ;;
    --out)    OUT=${2:-};    shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage ;;
    *) print -u2 -r -- "unknown argument: $1"; usage ;;
  esac
done
[[ -n $CONFIG ]] || { print -u2 -r -- "--config is required"; usage; }
[[ $NAME == */* || -z $NAME ]] && { print -u2 -r -- "--name is a folder name, not a path; use --out for a path"; exit 2; }
[[ -n $OUT ]] || OUT="$REPO_ROOT/.runs/$NAME"
CONFIG=${CONFIG:A} PLAN=${PLAN:A} OUT=${OUT:A}
cd "$REPO_ROOT" || exit 1

# Validate and expand the whole plan before sending anything.
SCHEDULE=$(uv run python -m e2e.drive.traffic_plan expand \
  --plan "$PLAN" --config "$CONFIG" --out "$OUT") || exit 2
INTERVAL=$(uv run python -m e2e.drive.traffic_plan interval --plan "$PLAN") || exit 2
BATCH_LINES=("${(@f)SCHEDULE}")
print "plan $PLAN: ${#BATCH_LINES} batches, one every ${INTERVAL}s; output in $OUT"

if (( DRY_RUN )); then
  typeset -A seen; failed=0
  for line in $BATCH_LINES; do
    words=("${(@Q)${(z)line}}")
    (( ${+seen[$words[2]]} )) && continue
    seen[$words[2]]=1
    log="$OUT/dry-run-$words[2].log"
    if uv run python -m e2e.drive.activity "${(@)words[3,-1]}" --dry-run > "$log" 2>&1; then
      print "  ok    $words[2] (first at $words[1])"
    else
      print "  FAIL  $words[2]: $(tail -3 "$log" | tr '\n' ' ')"; failed=1
    fi
  done
  exit $failed
fi

started=$EPOCHSECONDS
for (( i = 1; i <= ${#BATCH_LINES}; i++ )); do
  words=("${(@Q)${(z)BATCH_LINES[i]}}")
  batch=$words[1] scenario=$words[2]
  uv run python -m e2e.drive.activity "${(@)words[3,-1]}" > "$OUT/$batch.log" 2>&1 &
  print "$(date -u +%FT%TZ) started $batch $scenario" >> "$OUT/progress.log"
  (( i < ${#BATCH_LINES} )) || break
  # Start to start: sleep until this batch's slot ends, whatever the launch took.
  wait_for=$(( started + i * INTERVAL - EPOCHSECONDS ))
  (( wait_for > 0 )) && sleep $wait_for
done
wait
print "$(date -u +%FT%TZ) done" >> "$OUT/progress.log"
