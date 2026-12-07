# Deploying the AGP demo into a Google Cloud project

This guide takes an empty Google Cloud project to a running demo: data in BigQuery, two Cloud Run
services, and a portal that only signed-in, named people can open.

It takes about 15 minutes, most of it waiting. Every step can be run again safely.

**What was tested.** On 7 December 2026 these steps were run from a new clone into a new, empty
project (asia-southeast1, OneMap basemap), then everything was removed with the commands in
[Removing everything](#removing-everything) and the steps were run a second time from zero. Both runs
ended with a working demo. See [What was not tested](#what-was-not-tested) for the limits.

## What gets created

| Resource | Name | Notes |
|---|---|---|
| BigQuery datasets | `igp_core`, `igp_derived`, `igp_agency`, `igp_mock`, `igp_staging` | Under 50 MB in total. `igp_staging` is only used while loading |
| Cloud Run service | `igp-geo-api` | The analyses. Only the portal's service account may call it |
| Cloud Run service | `igp-portal` | The web page and the assistant. Behind Identity-Aware Proxy |
| Service accounts | `igp-build`, `igp-geo-api`, `igp-portal` | Each has only the roles it needs. `igp-portal` cannot read `igp_agency` |
| Artifact Registry repository | `igp-demo` | Holds the two container images |
| Cloud Storage bucket | `<project id>-igp-build` | Build sources. Not public |

Nothing is made public. Both services scale to zero when idle.

## Before you start

**The project**

- A billing account is linked to it. Without one the deployment stops at the first step.
- It belongs to an organization. Identity-Aware Proxy on Cloud Run needs one; a project created with a
  personal Gmail account and no organization will not work.
- You have the Owner role on it. (Narrower roles were not tested.)

**Your machine**

- `gcloud`, `bq` (both come with the Google Cloud SDK), `python3`, `curl`, `git`. The test used
  Python 3.13 on Linux; the data steps use only the standard library.
- You are signed in, and the deploying account is the active one:

  ```bash
  gcloud auth login <account>
  gcloud config set account <account>
  ```

  The data-loading step uses the active account; the deploy script uses `ACCOUNT` (which defaults to the
  active account). Keeping them the same avoids surprises.

**The basemap**

- For `BASEMAP=onemap` (SLA's OneMap, used in this guide): OneMap's Terms of Use ask you to register and
  accept the Developer Agreement before building a web application on it:
  https://www.onemap.gov.sg/apidocs/register. The tiles need no key.
- `BASEMAP=osm` (OpenStreetMap) needs nothing. `BASEMAP=google` needs extra steps: see
  [Google basemap](#google-basemap).

## Steps

### 1. Get the code and choose the settings

```bash
git clone git@github.com:dingyuxu/SLA-AGP.git
cd SLA-AGP

export PROJECT_ID=<project id>
export ACCOUNT=<account>
export BASEMAP=onemap
```

Keep these three variables set for every command below, including later updates. If `BASEMAP` is left
out, the portal is deployed with the OpenStreetMap basemap.

Other settings, all optional: `REGION` (default `asia-southeast1`), `PORTAL_MEMBERS` (who may open the
portal; default is the deploying account only), `AGENT_MODEL` (default `gemini-3.5-flash`),
`AGENT_MODEL_LOCATION` (default: the region). If you change `REGION`, also set `BQ_LOCATION` to the same
value before step 3.

### 2. Build the data (about 1.5 minutes)

These steps download public data and prepare it on your machine. They need no Google Cloud access and
only the Python standard library.

```bash
python3 pipeline/01_download.py            # 12 files from data.gov.sg, about 70 MB
python3 pipeline/02_fetch_osm.py           # walking and road network from OpenStreetMap
python3 pipeline/03_prepare.py
python3 pipeline/04_network.py
python3 pipeline/05_synth_demographics.py  # the synthetic resident figures
python3 pipeline/05b_mock_maps_data.py     # the mock opening hours and travel times
```

The files go to `data/`, which is not part of the repository.

### 3. Load the data into BigQuery (about 3.5 minutes)

```bash
python3 pipeline/06_load_bigquery.py
```

This creates the datasets, loads 18 tables and runs 17 cross-checks. It must end with
`all 17 checks passed`.

### 4. Check, then deploy (about 6 minutes)

```bash
deploy/deploy.sh check    # read-only: tools, project, billing, organization, data
deploy/deploy.sh all      # APIs, service accounts, images, both services, sign-in
```

`check` changes nothing and must end with `Ready for: deploy/deploy.sh all`.

`all` ends by printing the portal's address.

### 5. Open the portal

Open the address in a browser and sign in with an account in `PORTAL_MEMBERS`. The first page load
after a quiet period takes 10 to 15 seconds while the services start.

Walk through the four tabs and ask the assistant one question (the sample questions under the chat box
are a good start).

## Giving other people access

```bash
PORTAL_MEMBERS="user:a@example.com user:b@example.com group:team@example.com" deploy/deploy.sh access
```

- People are added to the portal only, not to the project.
- Accounts of the same organization as the project work straight away.
- Accounts of another organization need two more things that the script does not do: the organization's
  domain restriction policy (`iam.allowedPolicyMemberDomains`) must allow their domain, and the portal's
  Identity-Aware Proxy must be switched to a custom OAuth client in the console. Without these, they can
  sign in but are told they have no access.

To remove someone:

```bash
gcloud iap web remove-iam-policy-binding --resource-type=cloud-run --service=igp-portal --region=asia-southeast1 \
  --project=$PROJECT_ID --member=user:a@example.com --role=roles/iap.httpsResourceAccessor
```

## Checking the deployment

```bash
deploy/deploy.sh status
```

Both services should show `READY True`. Two quick checks that access is closed, using the addresses that
`status` prints (neither needs you to be signed in):

```bash
curl -s -o /dev/null -w '%{http_code}\n' <portal address>/          # 302: sent to Google sign-in
curl -s -o /dev/null -w '%{http_code}\n' <geo api address>/health   # 403: refused
```

For a deeper check, the repository has tests that recompute every analysis a second way and drive the
page in a headless browser; see "本地运行和检查" in the README.

## Updating after a code change

```bash
deploy/deploy.sh build      # build both images
deploy/deploy.sh services   # deploy them
```

Run both from the same directory, with `PROJECT_ID`, `ACCOUNT` and `BASEMAP` set as before. Chat history
is kept in memory and is cleared by a new deployment.

To rebuild the data, repeat steps 2 and 3 (`python3 pipeline/01_download.py --force` downloads again).

## Google basemap

Only if you want Google's map tiles and live opening hours in the facility pop-ups. Both are charged to
the project after the monthly free allowance. **This path was not part of the test on 7 December**; it
has only been run in the original demo project.

After steps 1 to 3, in this order:

```bash
export BASEMAP=google
deploy/deploy.sh infra    # service accounts and APIs
deploy/deploy.sh maps     # Map Tiles API, Places API, a browser key limited to the portal's address
GOOGLE_OAUTH_ACCESS_TOKEN=$(gcloud auth print-access-token) python3 pipeline/05c_match_google_places.py
python3 pipeline/06_load_bigquery.py   # again, to load the place IDs
deploy/deploy.sh all
```

Details and the terms that apply are in the "底图" and "数据" sections of the README.

## If something goes wrong

| What you see | Cause and fix |
|---|---|
| `check` reports `MISSING  no billing account is linked` | Link a billing account to the project in the console, then run `check` again |
| `check` reports `MISSING igp_core` (and the other datasets) | Step 3 has not been run for this project |
| `check` says no organization was found | The project is not in an organization; Identity-Aware Proxy on Cloud Run will not work. Use a project inside an organization |
| `PROJECT_ID is not set` | `export PROJECT_ID=<project id>` |
| `01_download.py` prints `rate limited (429); waiting` | data.gov.sg limits anonymous downloads. The script waits and retries by itself |
| `02_fetch_osm.py` fails | The public OpenStreetMap servers are sometimes busy. It tries three of them; run it again after a few minutes |
| `06_load_bigquery.py` fails with a permission error | The active `gcloud` account is not the one with access: `gcloud config set account <account>` |
| A build fails with `cannot run builds in this region` | Some new projects have no Cloud Build quota in some regions. Ask for quota in the console (IAM & Admin → Quotas → Cloud Build). This did not happen in the test |
| The `access` step fails with `Cloud Resource Manager API has not been used` | Run `deploy/deploy.sh infra` (it enables that API), wait a minute, then `deploy/deploy.sh access` |
| The portal says you have no access after signing in | Your account is not in `PORTAL_MEMBERS` (see [Giving other people access](#giving-other-people-access)), or it belongs to another organization |
| The map shows OpenStreetMap instead of OneMap | `BASEMAP` was not set when `services` or `all` ran. Set it and run `deploy/deploy.sh services` |
| The assistant answers with an error | Look at the portal's logs: `gcloud run services logs read igp-portal --region=asia-southeast1 --project=$PROJECT_ID --limit=50` |

## Removing everything

Tested on 7 December 2026: afterwards the project had no services, datasets, repository, bucket or
service accounts from the demo. APIs that were enabled stay enabled.

```bash
P=$PROJECT_ID; R=asia-southeast1
for s in igp-portal igp-geo-api; do gcloud run services delete $s --region=$R --project=$P --quiet; done
for d in igp_staging igp_core igp_derived igp_agency igp_mock; do bq rm -r -f $P:$d; done
gcloud artifacts repositories delete igp-demo --location=$R --project=$P --quiet
gcloud storage rm -r gs://$P-igp-build

gcloud projects remove-iam-policy-binding $P --member=serviceAccount:igp-build@$P.iam.gserviceaccount.com --role=roles/logging.logWriter
gcloud projects remove-iam-policy-binding $P --member=serviceAccount:igp-geo-api@$P.iam.gserviceaccount.com --role=roles/bigquery.jobUser
gcloud projects remove-iam-policy-binding $P --member=serviceAccount:igp-portal@$P.iam.gserviceaccount.com --role=roles/bigquery.jobUser
gcloud projects remove-iam-policy-binding $P --member=serviceAccount:igp-portal@$P.iam.gserviceaccount.com --role=roles/aiplatform.user
for a in igp-build igp-geo-api igp-portal; do gcloud iam service-accounts delete $a@$P.iam.gserviceaccount.com --project=$P --quiet; done
```

If the Google basemap was used, also remove the role `roles/serviceusage.serviceUsageConsumer` from
`igp-portal` (before deleting the account) and delete the API key `igp-portal-maps` in the console.

## Good to know

- **The figures can differ slightly from one deployment to the next.** The data pipeline downloads the
  current public data, and OpenStreetMap is edited every day. Between 23 November and 7 December 2026,
  21 of 1,694 walking distances changed by more than 10 metres, and one headline figure in the demo
  moved (371 to 368 seniors not enrolled near the first candidate site). Check the numbers on screen
  before quoting them.
- **Resident figures are synthetic and some data is mock.** The "Data details" button on the page lists
  which is which. This does not change with the project.
- **Cost.** With both services idle there is no compute charge. Using the demo costs a little for Cloud
  Run, BigQuery queries and Gemini calls.

## What was not tested

- A project in a different organization from the one used for the test. Organization policies differ,
  for example on which regions, services or sign-in domains are allowed.
- Signing in to the deployed portal and using the assistant there. The deployment was checked from the
  outside (services ready, sign-in required, analyses return the expected figures), and the page and the
  assistant were checked by running the same code on a workstation against the new project's data.
- The Google basemap from zero.
- Deploying with a role narrower than Owner.
