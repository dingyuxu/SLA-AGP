#!/usr/bin/env bash
# Deploy the demo to Cloud Run. Safe to run again: every step creates only what is missing.
# Step-by-step guide: DEPLOYMENT.md.
#
#   PROJECT_ID=<project id> deploy/deploy.sh check    # read-only: tools, project, billing, data
#   PROJECT_ID=<project id> deploy/deploy.sh all      # infra, build, services, access
#   ... deploy/deploy.sh infra              # APIs, Artifact Registry, service accounts, IAM
#   ... deploy/deploy.sh build              # build and push both images
#   ... deploy/deploy.sh services           # deploy both Cloud Run services
#   ... deploy/deploy.sh access             # put the portal behind IAP and let PORTAL_MEMBERS in
#   ... deploy/deploy.sh maps               # only for BASEMAP=google: Map Tiles and Places APIs, browser key
#   ... deploy/deploy.sh status             # show what is deployed
#
# Settings (environment variables): PROJECT_ID (required), ACCOUNT, REGION, PORTAL_MEMBERS, BASEMAP,
# AGENT_MODEL, AGENT_MODEL_LOCATION. Defaults are below.
#
# Who can reach what afterwards:
#   igp-geo-api  only the portal's service account (and project owners) can invoke it
#   igp-portal   only through Identity-Aware Proxy, for the members in PORTAL_MEMBERS
# Nothing is made public.
#
# Load the data first:  python3 pipeline/01_download.py ... pipeline/06_load_bigquery.py
set -euo pipefail
cd "$(dirname "$0")/.."

PROJECT_ID="${PROJECT_ID:?Set PROJECT_ID to the Google Cloud project to deploy into}"
REGION="${REGION:-asia-southeast1}"
ACCOUNT="${ACCOUNT:-$(gcloud config get-value account 2>/dev/null)}"
PORTAL_MEMBERS="${PORTAL_MEMBERS:-user:$ACCOUNT}"      # space-separated IAM members allowed through IAP
AGENT_MODEL="${AGENT_MODEL:-gemini-3.5-flash}"
AGENT_MODEL_LOCATION="${AGENT_MODEL_LOCATION:-$REGION}"
BASEMAP="${BASEMAP:-osm}"                               # osm | onemap | google | none  (see services/portal/main.py)
MAPS_KEY_NAME="${MAPS_KEY_NAME:-igp-portal-maps}"       # display name of the browser key used when BASEMAP=google
MAPS_EXTRA_REFERRERS="${MAPS_EXTRA_REFERRERS:-}"        # optional, comma-separated, e.g. http://127.0.0.1:8080/* for local runs
TAG="${TAG:-$(date -u +%Y%m%d-%H%M%S)}"

REPO="igp-demo"
REGISTRY="$REGION-docker.pkg.dev/$PROJECT_ID/$REPO"
BUILD_BUCKET="$PROJECT_ID-igp-build"
SA_BUILD="igp-build@$PROJECT_ID.iam.gserviceaccount.com"
SA_GEO="igp-geo-api@$PROJECT_ID.iam.gserviceaccount.com"
SA_PORTAL="igp-portal@$PROJECT_ID.iam.gserviceaccount.com"

export CLOUDSDK_CORE_DISABLE_PROMPTS=1 CLOUDSDK_CORE_INTERACTIVE_UX_STYLE=OFF
export CLOUDSDK_CORE_ACCOUNT="$ACCOUNT"   # bq follows gcloud's account
g() { gcloud --project="$PROJECT_ID" --account="$ACCOUNT" "$@"; }
say() { printf '\n== %s\n' "$*"; }

bind_project() {  # member role
  g projects add-iam-policy-binding "$PROJECT_ID" --member="$1" --role="$2" --condition=None --format=none
}

DATASETS="igp_core igp_derived igp_agency igp_mock"

has_dataset() { bq --project_id="$PROJECT_ID" show --format=none "$PROJECT_ID:$1" >/dev/null 2>&1; }

# Read-only checks before a first deployment. Changes nothing.
check() {
  local bad=0
  say "Tools on this machine"
  for t in gcloud bq python3 curl; do
    if command -v "$t" >/dev/null; then echo "  ok       $t"; else echo "  MISSING  $t"; bad=1; fi
  done
  say "Project $PROJECT_ID as $ACCOUNT"
  if ! g projects describe "$PROJECT_ID" --format='value(projectId,projectNumber)' >/dev/null 2>&1; then
    echo "  CANNOT READ the project: check the project id, and that $ACCOUNT is signed in (gcloud auth login) and has access"; return 1
  fi
  echo "  ok       project number $(g projects describe "$PROJECT_ID" --format='value(projectNumber)')"
  case "$(g billing projects describe "$PROJECT_ID" --format='value(billingEnabled)' 2>/dev/null)" in
    True) echo "  ok       billing is enabled" ;;
    False) echo "  MISSING  no billing account is linked to the project: Cloud Run, Cloud Build and Artifact Registry cannot be enabled without one"; bad=1 ;;
    *) echo "  CHECK    billing could not be read with this account: confirm in the console that a billing account is linked" ;;
  esac
  if g projects get-ancestors "$PROJECT_ID" --format='value(type)' 2>/dev/null | grep -q organization; then echo "  ok       the project belongs to an organization (needed for Identity-Aware Proxy on Cloud Run)"
  else echo "  CHECK    no organization found above the project: Identity-Aware Proxy on Cloud Run needs one"; fi
  say "Data in BigQuery (loaded by pipeline/06_load_bigquery.py)"
  for d in $DATASETS; do
    if has_dataset "$d"; then echo "  ok       $d"; else echo "  MISSING  $d"; bad=1; fi
  done
  say "Settings for this run"
  echo "  REGION=$REGION  BASEMAP=$BASEMAP  AGENT_MODEL=$AGENT_MODEL on $AGENT_MODEL_LOCATION"
  echo "  PORTAL_MEMBERS=$PORTAL_MEMBERS"
  if [ "$bad" = 0 ]; then echo; echo "Ready for: deploy/deploy.sh all"; else echo; echo "Fix the MISSING items first (see DEPLOYMENT.md)."; return 1; fi
}

infra() {
  for d in $DATASETS; do
    has_dataset "$d" || { echo "BigQuery dataset $d is missing in $PROJECT_ID. Load the data first: pipeline/06_load_bigquery.py (see DEPLOYMENT.md)." >&2; exit 1; }
  done
  say "APIs"
  # cloudresourcemanager: `gcloud iap web add-iam-policy-binding` (the access step) calls it in this project,
  # and it is off in a new project.
  g services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com aiplatform.googleapis.com \
    iam.googleapis.com iap.googleapis.com bigquery.googleapis.com cloudresourcemanager.googleapis.com

  say "Artifact Registry repository $REPO ($REGION)"
  g artifacts repositories describe "$REPO" --location="$REGION" --format="value(name)" 2>/dev/null ||
    g artifacts repositories create "$REPO" --repository-format=docker --location="$REGION" --description="SLA IGP demo images" --labels=app=sla-igp-demo

  say "Build staging bucket gs://$BUILD_BUCKET ($REGION)"
  g storage buckets describe "gs://$BUILD_BUCKET" --format="value(name)" 2>/dev/null ||
    g storage buckets create "gs://$BUILD_BUCKET" --location="$REGION" --uniform-bucket-level-access --public-access-prevention

  say "Service accounts"
  for pair in "igp-build:SLA IGP demo - image builds" "igp-geo-api:SLA IGP demo - Geo Analytics API" "igp-portal:SLA IGP demo - portal and agent"; do
    name="${pair%%:*}"
    g iam service-accounts describe "$name@$PROJECT_ID.iam.gserviceaccount.com" --format="value(email)" 2>/dev/null ||
      g iam service-accounts create "$name" --display-name="${pair#*:}"
  done

  say "IAM: build account (write logs, read build sources, push images)"
  bind_project "serviceAccount:$SA_BUILD" roles/logging.logWriter
  g storage buckets add-iam-policy-binding "gs://$BUILD_BUCKET" --member="serviceAccount:$SA_BUILD" --role=roles/storage.objectViewer --format=none
  g artifacts repositories add-iam-policy-binding "$REPO" --location="$REGION" --member="serviceAccount:$SA_BUILD" --role=roles/artifactregistry.writer --format=none

  say "IAM: runtime accounts"
  bind_project "serviceAccount:$SA_GEO" roles/bigquery.jobUser
  bind_project "serviceAccount:$SA_PORTAL" roles/bigquery.jobUser
  bind_project "serviceAccount:$SA_PORTAL" roles/aiplatform.user
  # Dataset access. The portal (and so the agent) is deliberately NOT granted igp_agency.
  # igp_mock holds made-up opening hours and travel times (no resident data); both services read it.
  bq --project_id="$PROJECT_ID" --location="$REGION" query --use_legacy_sql=false --format=none "
    GRANT \`roles/bigquery.dataViewer\` ON SCHEMA igp_core    TO 'serviceAccount:$SA_GEO', 'serviceAccount:$SA_PORTAL';
    GRANT \`roles/bigquery.dataViewer\` ON SCHEMA igp_derived TO 'serviceAccount:$SA_GEO', 'serviceAccount:$SA_PORTAL';
    GRANT \`roles/bigquery.dataViewer\` ON SCHEMA igp_agency  TO 'serviceAccount:$SA_GEO';
    GRANT \`roles/bigquery.dataViewer\` ON SCHEMA igp_mock    TO 'serviceAccount:$SA_GEO', 'serviceAccount:$SA_PORTAL';"
}

build() {
  for name in geo_api portal; do
    image="$REGISTRY/${name//_/-}:$TAG"
    say "Build $image"
    g builds submit "services/$name" --region="$REGION" --config=deploy/cloudbuild.yaml --substitutions="_IMAGE=$image" \
      --service-account="projects/$PROJECT_ID/serviceAccounts/$SA_BUILD" --gcs-source-staging-dir="gs://$BUILD_BUCKET/source" --suppress-logs
  done
  echo "$TAG" > deploy/.last_tag
}

maps_key_resource() {
  g services api-keys list --filter="displayName=$MAPS_KEY_NAME" --format="value(name)" | head -n 1
}

# Google basemap (BASEMAP=google): the Map Tiles API and a browser key for it. The key can be used
# only from the portal's own addresses (HTTP referrer) and only for the Map Tiles API. Billing:
# 2D map tiles are charged to this project after the monthly free allowance.
maps() {
  say "APIs for the Google basemap"
  g services enable tile.googleapis.com apikeys.googleapis.com places.googleapis.com
  # Places API (real opening hours in the facility pop-up): calls are made as the portal's service account
  # and charged to this project, which needs the right to use the project's enabled APIs.
  bind_project "serviceAccount:$SA_PORTAL" roles/serviceusage.serviceUsageConsumer
  PROJECT_NUMBER="$(g projects describe "$PROJECT_ID" --format='value(projectNumber)')"
  # Both address forms Cloud Run gives the service, plus any extra ones asked for.
  referrers="https://igp-portal-$PROJECT_NUMBER.$REGION.run.app/*"
  legacy="$(g run services describe igp-portal --region="$REGION" --format='value(status.url)' 2>/dev/null || true)"
  if [ -n "$legacy" ] && [ "$legacy/*" != "$referrers" ]; then referrers="$referrers,$legacy/*"; fi
  if [ -n "$MAPS_EXTRA_REFERRERS" ]; then referrers="$referrers,$MAPS_EXTRA_REFERRERS"; fi
  key="$(maps_key_resource)"
  if [ -z "$key" ]; then
    say "Create browser key '$MAPS_KEY_NAME' (referrers: $referrers)"
    # gcloud prints the new key, including its key string, as a status message: keep that off the terminal and out of logs.
    g services api-keys create --display-name="$MAPS_KEY_NAME" --allowed-referrers="$referrers" --api-target=service=tile.googleapis.com --no-user-output-enabled
  else
    say "Update browser key '$MAPS_KEY_NAME' (referrers: $referrers)"
    # Through the API Keys REST API: `gcloud services api-keys update` crashed in the gcloud release used on 1 Dec 2026.
    body="$(python3 -c 'import json, sys; print(json.dumps({"restrictions": {"browserKeyRestrictions": {"allowedReferrers": sys.argv[1].split(",")}, "apiTargets": [{"service": "tile.googleapis.com"}]}}))' "$referrers")"
    curl -sS --fail -o /dev/null -X PATCH "https://apikeys.googleapis.com/v2/$key?updateMask=restrictions" \
      -H "Authorization: Bearer $(g auth print-access-token)" -H "x-goog-user-project: $PROJECT_ID" -H "Content-Type: application/json" -d "$body"
  fi
}

services() {
  TAG="${TAG_OVERRIDE:-$(cat deploy/.last_tag)}"
  PORTAL_ENV="PROJECT_ID=$PROJECT_ID,BQ_LOCATION=$REGION,AGENT_MODEL=$AGENT_MODEL,AGENT_MODEL_LOCATION=$AGENT_MODEL_LOCATION,BASEMAP=$BASEMAP"
  if [ "$BASEMAP" = google ]; then
    # The key string is read from the project at deploy time; it is not kept in any file here.
    key="$(maps_key_resource)"
    [ -n "$key" ] || { echo "BASEMAP=google: no API key named '$MAPS_KEY_NAME'. Run: deploy/deploy.sh maps" >&2; exit 1; }
    PORTAL_ENV="$PORTAL_ENV,GOOGLE_MAPS_API_KEY=$(g services api-keys get-key-string "$key" --format='value(keyString)')"
  fi
  say "Deploy igp-geo-api ($TAG)"
  g run deploy igp-geo-api --region="$REGION" --image="$REGISTRY/geo-api:$TAG" --service-account="$SA_GEO" \
    --no-allow-unauthenticated --ingress=all --memory=1Gi --cpu=1 --cpu-boost --min-instances=0 --max-instances=2 --concurrency=20 \
    --set-env-vars="PROJECT_ID=$PROJECT_ID,BQ_LOCATION=$REGION,MIN_CELL=5" --labels=app=sla-igp-demo
  GEO_URL="$(g run services describe igp-geo-api --region="$REGION" --format='value(status.url)')"
  g run services add-iam-policy-binding igp-geo-api --region="$REGION" --member="serviceAccount:$SA_PORTAL" --role=roles/run.invoker --format=none

  say "Deploy igp-portal ($TAG)"
  # One instance: chat sessions are kept in memory (the target architecture uses Agent Platform Sessions).
  g run deploy igp-portal --region="$REGION" --image="$REGISTRY/portal:$TAG" --service-account="$SA_PORTAL" \
    --no-allow-unauthenticated --ingress=all --memory=1Gi --cpu=1 --cpu-boost --min-instances=0 --max-instances=1 --concurrency=40 --timeout=600 \
    --set-env-vars="$PORTAL_ENV,GEO_API_URL=$GEO_URL" \
    --labels=app=sla-igp-demo
}

access() {
  say "Identity-Aware Proxy on igp-portal"
  g run services update igp-portal --region="$REGION" --iap
  PROJECT_NUMBER="$(g projects describe "$PROJECT_ID" --format='value(projectNumber)')"
  g beta services identity create --service=iap.googleapis.com --format=none
  g run services add-iam-policy-binding igp-portal --region="$REGION" --role=roles/run.invoker --format=none \
    --member="serviceAccount:service-$PROJECT_NUMBER@gcp-sa-iap.iam.gserviceaccount.com"
  for member in $PORTAL_MEMBERS; do
    say "Allow $member through IAP"
    g iap web add-iam-policy-binding --resource-type=cloud-run --service=igp-portal --region="$REGION" \
      --member="$member" --role=roles/iap.httpsResourceAccessor --format=none
  done
}

status() {
  g run services list --region="$REGION" --filter="metadata.labels.app=sla-igp-demo" \
    --format="table(metadata.name,status.url,status.conditions[0].status:label=READY,spec.template.spec.serviceAccountName:label=RUNS_AS)"
  echo
  echo "Open the portal (sign in as one of: $PORTAL_MEMBERS):"
  g run services describe igp-portal --region="$REGION" --format='value(status.url)'
}

case "${1:-}" in
  check | infra | build | services | access | status | maps) "$1" ;;
  all) infra; build; if [ "$BASEMAP" = google ]; then maps; fi; services; access; status ;;
  *) sed -n '2,22p' "$0"; exit 2 ;;
esac
