#!/usr/bin/env bash
set -e
alembic upgrade head
exec uvicorn backend.app:app --host 0.0.0.0 --port "${PORT:-10000}" --workers 1 --no-server-header
