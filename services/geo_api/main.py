"""Geo Analytics API: layers and analysis recipes for the SLA IGP demo.

Callers: the portal (map and dashboards) and the agent (as tools). In the target architecture
the same OpenAPI document is what Apigee would expose to external agents as MCP tools.

Access is controlled by Cloud Run IAM; the service itself is not reachable without an identity
token for a principal that holds roles/run.invoker.
"""
import contextlib
import logging
import os
import threading
from typing import Optional

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field

import recipes
from store import Store

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
log = logging.getLogger("geo_api")

PROJECT = os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ["PROJECT_ID"]
LOCATION = os.environ.get("BQ_LOCATION", "asia-southeast1")

store = Store(PROJECT, LOCATION)


@contextlib.asynccontextmanager
async def lifespan(_app):
    # Load in the background so the container starts listening at once; requests wait on the same lock.
    def run():
        try:
            store.ensure_loaded()
        except Exception:  # noqa: BLE001 - logged; the next request retries the load
            log.exception("warm-up load failed")
    threading.Thread(target=run, daemon=True).start()
    yield


app = FastAPI(
    title="SLA IGP demo - Geo Analytics API",
    version="0.1.0",
    description="Layers and deterministic analysis recipes over Queenstown. Resident figures are synthetic.",
    lifespan=lifespan,
)


def loaded():
    try:
        store.ensure_loaded()
    except Exception as e:  # noqa: BLE001
        log.exception("data load failed")
        raise HTTPException(status_code=503, detail=f"data not available: {type(e).__name__}") from e
    return store


class Site(BaseModel):
    id: Optional[str] = Field(None, max_length=40)
    name: Optional[str] = Field(None, max_length=120)
    lon: float = Field(..., ge=103.6, le=104.1, description="WGS84 longitude")
    lat: float = Field(..., ge=1.15, le=1.48, description="WGS84 latitude")


class CatchmentRequest(BaseModel):
    sites: list[Site] = Field(..., min_length=1, max_length=20)
    radius_m: float = Field(300, ge=50, le=1500, description="Walking distance in metres")


class MismatchRequest(BaseModel):
    min_gain_m: float = Field(0, ge=0, le=1000, description="Count a block only if another centre is closer by at least this many metres")


class FacilityGapRequest(BaseModel):
    layer: str = Field(..., description="eldercare, clinic, family_service, social_service_agency, community_club or community_garden")
    radius_m: float = Field(400, ge=50, le=3000, description="Walking distance in metres")
    open_at: str = Field("any", max_length=40, description="Count only facilities open at this time (MOCK opening hours): any, weekday_day, "
                                                           "weekday_evening, saturday_morning or sunday_morning")


    group: str = Field("seniors_living_alone", max_length=40, description="Resident group to count beyond reach: seniors_living_alone, seniors_65_plus, "
                       "seniors_mobility_limited, seniors_dementia, seniors_low_income, seniors_not_enrolled, households_with_children or households_rental")


class TransportRequest(BaseModel):
    period: str = Field("weekday_am_peak", max_length=40, description="weekday_am_peak, weekday_midday, weekday_pm_peak, weekday_evening or weekend_day")
    slack_min: float = Field(5, ge=0, le=30, description="Minutes over the free-flow time that still count as on time")


# Not /healthz: Cloud Run reserves some paths ending in "z" and answers them itself with a 404.
@app.get("/health", include_in_schema=False)
def health():
    return {"status": "ok", "data_loaded": store._loaded}


@app.get("/v1/meta", summary="What the demo data is and where it came from")
def meta():
    s = loaded()
    return {
        "study_area": "Queenstown planning area, Singapore: seven URA subzones with HDB blocks",
        "bounds_wsen": s.bounds,
        "min_cell": recipes.MIN_CELL,
        "notes": [
            recipes.SYNTHETIC_NOTE,
            recipes.SEX_NOTE,
            recipes.PROFILE_NOTE,
            recipes.NETWORK_NOTE,
            recipes.HOURS_NOTE,
            recipes.TRANSPORT_NOTE,
            "Centre assignment is a demo assumption derived from public layers; two centres are stand-in facilities.",
            "The proposal names eight sub-regions. Seven are URA subzones; 'Dawson' is not, so the demo has seven.",
        ],
        "catalog": s.catalog,
        "network": s.network_meta,
        "facility_layers": sorted({f["layer"] for f in s.facilities}),
        "resident_groups": [{"id": k, "label": v[0], "short": v[1]} for k, v in recipes.GROUPS.items()],
        "open_at_options": [{"id": k, "label": v[0]} for k, v in recipes.OPEN_AT.items()],
        "transport_periods": [{"id": k, "label": v[0]} for k, v in recipes.PERIODS.items()],
        "counts": {"subregions": len(s.subregions), "residential_blocks": len(s.blocks),
                   "facilities": len(s.facilities), "centres": len(s.centres), "transport_routes": len(s.routes)},
    }


@app.get("/v1/layers/subregions", summary="The seven sub-regions as GeoJSON")
def layer_subregions():
    return loaded().subregions_geojson()


@app.get("/v1/layers/blocks", summary="Residential HDB blocks as GeoJSON (no resident data)")
def layer_blocks():
    return loaded().blocks_geojson()


@app.get("/v1/layers/facilities", summary="Community touchpoints as GeoJSON")
def layer_facilities(layer: Optional[str] = Query(None, description="Restrict to one facility layer")):
    return loaded().facilities_geojson(layer)


@app.get("/v1/layers/centres", summary="The assigned eldercare centre of each sub-region as GeoJSON")
def layer_centres():
    return loaded().centres_geojson()


@app.get("/v1/blocks/search", summary="Find residential blocks by address text or postal code")
def search_blocks(q: str = Query(..., min_length=1, max_length=60), limit: int = Query(10, ge=1, le=50)):
    s = loaded()
    words = q.upper().replace(",", " ").split()
    hits = []
    for b in s.blocks.values():
        text = f"{b['address']} {b['postal_code']} {b['subregion']}"
        if all(w in text for w in words):
            hits.append({k: b[k] for k in ("block_id", "address", "postal_code", "subregion", "lon", "lat")})
    return {"query": q, "count": len(hits), "blocks": hits[:limit]}


@app.get("/v1/recipes/candidate_sites", summary="Five illustrative candidate sites for service planning")
def candidate_sites():
    return recipes.candidate_sites(loaded())


@app.post("/v1/recipes/walking_catchment", summary="Residents within walking distance of one or more sites")
def walking_catchment(req: CatchmentRequest):
    try:
        return recipes.walking_catchment(loaded(), [s.model_dump() for s in req.sites], req.radius_m)
    except recipes.RecipeError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e


@app.post("/v1/recipes/centre_mismatch", summary="Seniors living alone who are closer to another sub-region's centre")
def centre_mismatch(req: MismatchRequest):
    return recipes.centre_mismatch(loaded(), req.min_gain_m)


@app.post("/v1/recipes/facility_gap", summary="Facilities per sub-region and seniors living alone beyond walking distance of one")
def facility_gap(req: FacilityGapRequest):
    try:
        return recipes.facility_gap(loaded(), req.layer, req.radius_m, req.open_at, req.group)
    except recipes.RecipeError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e


@app.post("/v1/recipes/transport_reliability", summary="Road travel time from each eldercare centre to two hospitals in a time window (MOCK travel times)")
def transport_reliability(req: TransportRequest):
    try:
        return recipes.transport_reliability(loaded(), req.period, req.slack_min)
    except recipes.RecipeError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
