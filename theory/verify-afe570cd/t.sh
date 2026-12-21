#!/bin/sh
# Run pytest on the verify DB without xdist: t.sh <pytest args>
export MYCELIUM_DATABASE_URL='postgresql+asyncpg://mycelium_app:mycelium_app@localhost:5519/mycelium'
export MYCELIUM_DATABASE_URL_SYNC='postgresql+psycopg://mycelium:mycelium@localhost:5519/mycelium'
export MYCELIUM_DB_APP_PASSWORD=mycelium_app
cd /home/angelo/data/WORK/mycelium/.claude/worktrees/agent-af7f8ec109da38a4e
timeout 1200 uv run pytest -q -p no:cacheprovider -p no:randomly "$@" 2>&1 | grep -E '^(FAILED|ERROR|[0-9]+ (passed|failed)|=+ .*(passed|failed|error))|Error:|assert' | tail -15
