#!/bin/sh
set -eu

env PYTHONPATH=../../apps/api:../../apps/worker:../../apps/demo-agent:../../packages/argus-sdk/src \
  ../../.venv/bin/python ../../tests/e2e_server.py &
api_pid=$!
web_pid=""

cleanup() {
  if [ -n "$web_pid" ]; then
    kill "$web_pid" 2>/dev/null || true
    wait "$web_pid" 2>/dev/null || true
  fi
  kill "$api_pid" 2>/dev/null || true
  wait "$api_pid" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

attempt=0
until curl --fail --silent http://127.0.0.1:8010/live >/dev/null; do
  attempt=$((attempt + 1))
  if [ "$attempt" -ge 100 ]; then
    echo "E2E API did not become ready" >&2
    exit 1
  fi
  sleep 0.1
done

env NEXT_PUBLIC_ARGUS_API_URL=http://127.0.0.1:8010 \
  ./node_modules/.bin/next dev --hostname 127.0.0.1 --port 3010 &
web_pid=$!
wait "$web_pid"
