#!/usr/bin/env bash
# Run both services on this machine for development. Listens on 127.0.0.1 only.
#
#   PROJECT_ID=my-project scripts/dev.sh                          # uses the active gcloud account
#   PROJECT_ID=my-project ACCOUNT=me@example.com scripts/dev.sh
#   BASEMAP=google GOOGLE_MAPS_API_KEY=... scripts/dev.sh   # the key must allow http://127.0.0.1:8080/* as referrer
#
# The services normally run as their own service accounts on Cloud Run. Locally they use a
# short-lived access token for your gcloud account instead (GOOGLE_OAUTH_ACCESS_TOKEN). The
# token lasts about an hour; restart the script when calls start failing with 401.
set -euo pipefail
cd "$(dirname "$0")/.."

PROJECT_ID="${PROJECT_ID:?Set PROJECT_ID to the Google Cloud project that holds the data}"
ACCOUNT="${ACCOUNT:-$(gcloud config get-value account 2>/dev/null)}"
GEO_PORT="${GEO_PORT:-8081}"
PORTAL_PORT="${PORTAL_PORT:-8080}"

GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token --account="$ACCOUNT")"
export GOOGLE_OAUTH_ACCESS_TOKEN PROJECT_ID
echo "project $PROJECT_ID as $ACCOUNT"

trap 'kill 0' EXIT INT TERM
(cd services/geo_api && exec ../../.venv/bin/uvicorn main:app --host 127.0.0.1 --port "$GEO_PORT" --log-level info) &
(cd services/portal && GEO_API_URL="http://127.0.0.1:$GEO_PORT" GEO_API_AUTH=none BASEMAP="${BASEMAP:-osm}" \
  exec ../../.venv/bin/uvicorn main:app --host 127.0.0.1 --port "$PORTAL_PORT" --log-level info) &
echo "portal: http://127.0.0.1:$PORTAL_PORT   geo api: http://127.0.0.1:$GEO_PORT/docs"
wait
