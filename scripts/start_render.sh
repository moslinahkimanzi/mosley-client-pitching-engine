#!/usr/bin/env bash
set -e
if [ ${#MCAS_SECRET_KEY} -lt 40 ]; then
  export MCAS_SECRET_KEY="${MCAS_SECRET_KEY}${MCAS_SECRET_KEY}"
fi
alembic upgrade head
exec uvicorn backend.app:app --host 0.0.0.0 --port "${PORT:-10000}" --workers 1 --no-server-header
