#!/bin/sh
# Cron entry point: run one Dagster job in a fresh container, then alert on a failed or hung
# run, a strategy run that did not trade the paper account, a kill trip, a position in error or
# a pushed universe older than 4 days. ALERT_URL in .env (for example an ntfy.sh topic URL)
# receives a one-line POST; without it the alert only reaches the log.
set -u
cd /opt/contextual
LOG=/opt/contextual-data/jobs.log
COMPOSE="docker compose -f docker-compose.yml -f deploy/strategy-server/compose.yml"
ALERT_URL=$(sed -n 's/^ALERT_URL=//p' .env)

alert() {
  echo "$(date -Is) ALERT $*" >>"$LOG"
  [ -n "$ALERT_URL" ] && curl -fsS -m 20 -d "Contextual server: $*" "$ALERT_URL" >/dev/null
}

echo "$(date -Is) start $1" >>"$LOG"
# The signal run takes about five minutes and the 10:45 and 11:15 runs send entries and their
# retries until 12:00; a hung one would hold the job's lock all morning.
if timeout -k 1m 40m $COMPOSE run --rm --name "contextual-job-$1" --no-deps -T dagster-code \
  dagster job execute \
  -m quant_research.orchestration.definitions -j "$1" \
  -c /app/dagster/in_process.yaml >>"$LOG" 2>&1; then
  echo "$(date -Is) done $1" >>"$LOG"
  ran=1
else
  # The time limit ends only the compose client; the container would run on with the lock.
  docker rm -f "contextual-job-$1" >/dev/null 2>&1
  alert "$1 failed, see $LOG"
fi
# A run that is blocked, lost its keys (shadow) or could not read prices still exits 0.
if [ "$1" = strategy_layers_job ] && [ -n "${ran:-}" ]; then
  state=$($COMPOSE exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d quant_research -tAc "$0"' "
    SELECT concat_ws(' ', status, metrics->>'mode', metrics->'overlay'->>'mode',
      coalesce(metrics->>'status', metrics->'overlay'->>'status',
        CASE json_typeof(metrics->'signals') WHEN 'string' THEN metrics->>'signals' END, 'ok'))
    FROM workflow_runs WHERE workflow_name = 'strategy_layers'
    ORDER BY started_at DESC LIMIT 1")
  case "$state" in
    "succeeded paper paper ok" | "succeeded paper paper paper_stop") ;;
    *) alert "strategy_layers_job ended as: ${state:-unknown, the check failed}" ;;
  esac
  # A kill trip is permanent; say so for the day it happens (health keeps showing it).
  killed=$($COMPOSE exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d quant_research -tAc "$0"' "
    SELECT string_agg(path, ', ') FROM paper_path_kill_events
    WHERE path IN (SELECT layer FROM strategy_positions)
      AND created_at > now() - interval '1 day'")
  [ -z "$killed" ] || alert "kill rule tripped, no new entries for: $killed"
fi
errors=$($COMPOSE exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d quant_research -tAc \
  "SELECT count(*) FROM strategy_positions WHERE status = '"'error'"'
   OR (status = '"'open'"' AND details::jsonb ? '"'stop_refused'"')"')
[ "$errors" = 0 ] || alert "strategy positions in error or without a stop: ${errors:-unknown, the check failed}"
[ -z "$(find /opt/contextual-data/universe.json -mmin +5760 2>/dev/null)" ] ||
  alert "the Mac has not pushed a universe for over 4 days"
