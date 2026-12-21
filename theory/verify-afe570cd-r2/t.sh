#!/bin/sh
# Run pytest without xdist on the verification database: t.sh <pytest args>.
# Without -n on purpose: the root conftest clones one database per xdist
# worker from a template, so a trigger disabled on the main test database
# does not reach an xdist run.
#   W     the worktree (default: the one this file sits in)
#   PORT  the test database's port (default 5528)
W=${W:-$(cd "$(dirname "$0")/../.." && pwd)}
PORT=${PORT:-5528}
export MYCELIUM_DATABASE_URL="postgresql+asyncpg://mycelium_app:mycelium_app@localhost:$PORT/mycelium"
export MYCELIUM_DATABASE_URL_SYNC="postgresql+psycopg://mycelium:mycelium@localhost:$PORT/mycelium"
export MYCELIUM_DB_APP_PASSWORD=mycelium_app
cd "$W" || exit 2
timeout 1200 uv run pytest -q -p no:cacheprovider -p no:randomly "$@" 2>&1 |
  grep -E '^(FAILED|ERROR|[0-9]+ (passed|failed)|=+ .*(passed|failed|error))' | tail -15
