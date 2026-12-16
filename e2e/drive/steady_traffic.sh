#!/bin/zsh
# Drive traffic on a schedule: one batch every <interval_seconds> of the plan, start to
# start, each batch one `e2e.drive.activity` run. Batches overlap when one runs long.
#
#   e2e/drive/steady_traffic.sh --config <your deploy config> [--plan <plan.json>]
#                               [--run-name <name>] [--out <dir>]
#                               [--batches N] [--interval SECONDS] [--dry-run]
#
# --config  the file you passed to `deploy apply` (any name). Required. The driver reads
#           the region, resource manifest, span log group and auth from it.
# --plan    default config/traffic-plan.json.
# --run-name names this run. Default traffic-<UTC timestamp>. It is the output folder,
#           .runs/<run name>/ (git-ignored), and the session id prefix,
#           finres-<run name>-b<N>-..., so the run's sessions are findable in the console.
#           Letters, digits, '-' and '_', up to 40 characters.
# --out     an explicit output directory instead of .runs/<run name>.
# --batches, --interval  override the plan's batches / interval_seconds, e.g. a trial:
#           --batches 9 --interval 30 runs every rotation scenario once in ~8 minutes.
# --dry-run expand the plan and dry-run one batch of each scenario; send nothing. Writes
#           to a temporary folder, so the run name stays free for the real run.
#
# A run name (or --out) whose folder already holds files is refused: reusing it would
# overwrite that run's logs and mix two runs' sessions under one prefix.
#
# Long runs: `caffeinate -i nohup e2e/drive/steady_traffic.sh --config ... >/dev/null 2>&1 &`
# The script prints the output folder first; `tail <folder>/progress.log` to follow it.
set -u
zmodload zsh/datetime   # EPOCHSECONDS
SCRIPT=${0:A}   # captured here: inside a function zsh's $0 is the function name
usage() { sed -n '2,26p' "$SCRIPT" | sed 's/^# \{0,1\}//'; exit 2; }

REPO_ROOT=${SCRIPT:h:h:h}
CONFIG="" PLAN="$REPO_ROOT/config/traffic-plan.json" OUT="" DRY_RUN=0
OVERRIDES=()
RUN_NAME="traffic-$(date -u +%Y%m%dT%H%M%SZ)"
while (( $# )); do
  case $1 in
    --config) CONFIG=${2:-}; shift 2 ;;
    --plan)   PLAN=${2:-};   shift 2 ;;
    --run-name) RUN_NAME=${2:-}; shift 2 ;;
    --out)    OUT=${2:-};    shift 2 ;;
    --batches|--interval) [[ -n ${2:-} ]] || usage; OVERRIDES+=($1 $2); shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage ;;
    *) print -u2 -r -- "unknown argument: $1"; usage ;;
  esac
done
[[ -n $CONFIG ]] || { print -u2 -r -- "--config is required"; usage; }
[[ $RUN_NAME =~ '^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$' ]] || {
  print -u2 -r -- "--run-name must be 1-40 letters, digits, '-' or '_' (it is a folder name and a session id prefix)"; exit 2; }
[[ -n $OUT ]] || OUT="$REPO_ROOT/.runs/$RUN_NAME"
CONFIG=${CONFIG:A} PLAN=${PLAN:A} OUT=${OUT:A}
if (( DRY_RUN )); then
  OUT=$(mktemp -d "${${TMPDIR:-/tmp}%/}/steady-traffic-dry-run.XXXXXX") || exit 1
elif [[ -d $OUT && -n $(ls -A "$OUT" 2>/dev/null) ]]; then
  print -u2 -r -- "$OUT already holds a run. Choose another --run-name (or --out); reusing it would overwrite that run's logs and reuse its session id prefix finres-$RUN_NAME-."
  exit 2
fi
cd "$REPO_ROOT" || exit 1

# Validate and expand the whole plan before sending anything.
SCHEDULE=$(uv run python -m e2e.drive.traffic_plan expand \
  --plan "$PLAN" --config "$CONFIG" --out "$OUT" --run-name "$RUN_NAME" $OVERRIDES) || exit 2
INTERVAL=$(uv run python -m e2e.drive.traffic_plan interval --plan "$PLAN" $OVERRIDES) || exit 2
BATCH_LINES=("${(@f)SCHEDULE}")
print "run $RUN_NAME, plan $PLAN: ${#BATCH_LINES} batches, one every ${INTERVAL}s"
print "output in $OUT; session ids start finres-$RUN_NAME-"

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
