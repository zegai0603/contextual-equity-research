#!/bin/sh
# Cron entry point for the closed-end fund year-end basket (services/cef_basket.py): one pass of
# `cli cef-basket` in a fresh container. It is not a Dagster job and reads no database. The pass
# sends orders only on its buy day and from its sell day; any other pass logs a one-line report.
set -u
cd /opt/contextual
LOG=/opt/contextual-data/jobs.log
ALERT_URL=$(sed -n 's/^ALERT_URL=//p' .env)

echo "$(date -Is) start cef-basket" >>"$LOG"
if timeout -k 1m 10m docker compose -f docker-compose.yml -f deploy/strategy-server/compose.yml \
  run --rm --name contextual-cef-basket --no-deps -T dagster-code \
  python -m quant_research.cli cef-basket >>"$LOG" 2>&1; then
  echo "$(date -Is) done cef-basket" >>"$LOG"
else
  # The time limit ends only the compose client; the container would run on.
  docker rm -f contextual-cef-basket >/dev/null 2>&1
  echo "$(date -Is) ALERT cef-basket failed" >>"$LOG"
  [ -n "$ALERT_URL" ] && curl -fsS -m 20 -d "Contextual server: cef-basket failed, see $LOG" "$ALERT_URL" >/dev/null
fi
