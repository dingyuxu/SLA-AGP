"""Portal backend: serves the WebGIS page, proxies recipe calls, and streams the agent's replies.

Access: on Cloud Run the service sits behind Identity-Aware Proxy; the browser never talks to
the Geo Analytics API or to the model directly.
"""
import asyncio
import json
import logging
import os
import pathlib
import re
import time

import httpx
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from google.adk.agents.run_config import RunConfig, StreamingMode
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types
from pydantic import BaseModel, Field

import agent
import geo_client

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
log = logging.getLogger("portal")

APP_NAME = "geospace"
STATIC_DIR = pathlib.Path(__file__).parent / "static"

# Basemap choices. "osm" follows the OpenStreetMap tile usage policy (attribution shown, tiles
# requested by the browser with its normal Referer, no bulk download).
# "onemap" is SLA's basemap (https://www.onemap.gov.sg/docs/maps/). Two conditions from SLA:
#   * The Terms of Use ask anyone building a web application on OneMap to register and accept the
#     Developer Agreement first. Deploy with BASEMAP=onemap only once that has been done.
#   * The basemap page requires the OneMap logo and attribution; the string below is the one that
#     page gives, unchanged. The tiles are shown as served (no opacity or colour change).
# "google" is Google's roadmap from the Map Tiles API. The browser opens the tile session and
# requests the tiles itself, so GOOGLE_MAPS_API_KEY is a browser key: restrict it to this site's
# address (HTTP referrer) and to the Map Tiles API. The page shows the tiles as served, with the
# Google Maps logo and the data attribution the API returns for the current view, as the Map
# Tiles API policies require.
GOOGLE_MAPS_API_KEY = os.environ.get("GOOGLE_MAPS_API_KEY", "")
GOOGLE_TILE_ORIGIN = os.environ.get("GOOGLE_TILE_ORIGIN", "https://tile.googleapis.com")   # changed only by tests
BASEMAPS = {
    "osm": {
        "name": "OpenStreetMap",
        "tiles": ["https://tile.openstreetmap.org/{z}/{x}/{y}.png"],
        "maxzoom": 19,
        "attribution": '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a> contributors',
    },
    "onemap": {
        "name": "OneMap",
        "tiles": [os.environ.get("ONEMAP_TILE_ORIGIN", "https://www.onemap.gov.sg") + "/maps/tiles/Default/{z}/{x}/{y}.png"],   # origin changed only by tests
        "minzoom": 11,
        "maxzoom": 19,
        "as_served": True,
        "attribution": '<img src="https://www.onemap.gov.sg/web-assets/images/logo/om_logo.png" style="height:20px;width:20px;"/>&nbsp;'
                       '<a href="https://www.onemap.gov.sg/" target="_blank" rel="noopener noreferrer">OneMap</a>&nbsp;&copy;&nbsp;contributors&nbsp;&#124;&nbsp;'
                       '<a href="https://www.sla.gov.sg/" target="_blank" rel="noopener noreferrer">Singapore Land Authority</a>',
    },
    "google": {
        "name": "Google Maps",
        "provider": "google",
        "origin": GOOGLE_TILE_ORIGIN,
        "key": GOOGLE_MAPS_API_KEY,
        "session": {"mapType": "roadmap", "language": "en", "region": "SG"},
        "maxzoom": 22,
    },
    "none": None,
}
BASEMAP = os.environ.get("BASEMAP", "osm")
if BASEMAP not in BASEMAPS:
    raise RuntimeError(f"BASEMAP must be one of {sorted(BASEMAPS)}")
if BASEMAP == "google" and not GOOGLE_MAPS_API_KEY:
    raise RuntimeError("BASEMAP=google needs GOOGLE_MAPS_API_KEY (a browser key restricted to the Map Tiles API)")

# Real opening hours, fetched live from Google Maps (Places API) when a user opens a facility.
# What the Google Maps Platform terms require, and how this file keeps to it:
#   * Places content may be shown only with a Google map -> on only when BASEMAP=google.
#   * Places content may not be stored or cached; the place ID may -> the place IDs sit in
#     igp_core.facility_places, every request goes to Google, nothing is kept here, and the
#     browser is told not to keep the answer (Cache-Control: no-store).
#   * Places content is not handed to the language model -> the agent has no tool for this, and
#     the hours take no part in any recipe. The "Open at" filter keeps using mock hours.
PLACES_ORIGIN = os.environ.get("PLACES_ORIGIN", "https://places.googleapis.com").rstrip("/")   # changed only by tests
PLACE_HOURS = BASEMAP == "google" and os.environ.get("PLACE_HOURS", "on") != "off"
PLACE_FIELDS = "id,displayName,businessStatus,googleMapsUri,regularOpeningHours.weekdayDescriptions,attributions"
MAPS_SOLUTION_ID = "gmp_git_agentskills_v1"

# The portal forwards only these Geo Analytics API paths.
GEO_PATHS = re.compile(r"^v1/(meta|layers/(subregions|blocks|facilities|centres)|blocks/search|recipes/(candidate_sites|walking_catchment|centre_mismatch|facility_gap|transport_reliability))$")

sessions = InMemorySessionService()
runner = Runner(app_name=APP_NAME, agent=agent.build_agent(), session_service=sessions)

app = FastAPI(title="SLA IGP demo portal", docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    # Tile servers need the Referer; this policy sends the origin only.
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    else:
        # Page files: the browser may keep a copy but must check it against the server before each use.
        # Without this, browsers guess a lifetime and can run an old app.js against a new /api/config.
        response.headers.setdefault("Cache-Control", "no-cache")
    return response


# Not /healthz: Cloud Run reserves some paths ending in "z" and answers them itself with a 404.
@app.get("/health", include_in_schema=False)
def health():
    return {"status": "ok"}


@app.get("/api/config")
def config(request: Request):
    return {
        "basemap": BASEMAPS[BASEMAP],
        "model": agent.MODEL,
        "model_location": agent.MODEL_LOCATION,
        "place_hours": PLACE_HOURS,   # real opening hours, live from Google Maps, in the facility pop-up
        "user": _user(request),
    }


def _user(request: Request):
    """Signed-in user as reported by Identity-Aware Proxy, e.g. 'accounts.google.com:name@example.com'."""
    value = request.headers.get("x-goog-authenticated-user-email", "")
    return value.split(":", 1)[-1] or "local-dev"


_places = {"client": None, "credentials": None, "ids": {}, "ids_at": 0.0}


def _places_token():
    """An access token for the Places API: the service account on Cloud Run, the developer's token locally."""
    dev = os.environ.get("GOOGLE_OAUTH_ACCESS_TOKEN")
    if dev:
        return dev
    import google.auth
    import google.auth.transport.requests
    if _places["credentials"] is None:
        _places["credentials"], _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    if not _places["credentials"].valid:
        _places["credentials"].refresh(google.auth.transport.requests.Request())
    return _places["credentials"].token


async def _places_call(method, path, **kwargs):
    if _places["client"] is None:
        _places["client"] = httpx.AsyncClient(timeout=15)
    token = await asyncio.to_thread(_places_token)
    headers = {"Authorization": f"Bearer {token}", "X-Goog-User-Project": agent.PROJECT, "X-Goog-Maps-Solution-ID": MAPS_SOLUTION_ID, **kwargs.pop("headers", {})}
    return await _places["client"].request(method, f"{PLACES_ORIGIN}/v1/{path}", headers=headers, **kwargs)


async def _place_id(facility_id):
    """The Google Maps place ID matched to a facility, or None. Place IDs may be kept, so the list is held for ten minutes."""
    if not _places["ids"] or time.time() - _places["ids_at"] > 600:
        ok, body = await geo_client.call("GET", "v1/layers/facilities")
        if not ok:
            raise HTTPException(status_code=502, detail="Geo Analytics API unreachable")
        _places["ids"] = {f["properties"]["facility_id"]: f["properties"].get("google_place_id") for f in body["features"]}
        _places["ids_at"] = time.time()
    return _places["ids"].get(facility_id)


@app.get("/api/places/hours")
async def place_hours(facility_id: str = Query(..., pattern=r"^[A-Za-z0-9_-]{1,60}$")):
    """Opening hours of one facility, asked from Google Maps now. Nothing is stored on the way."""
    if not PLACE_HOURS:
        raise HTTPException(status_code=404, detail="Opening hours from Google Maps are shown only with the Google basemap")
    place_id = await _place_id(facility_id)
    if not place_id:
        raise HTTPException(status_code=404, detail="No Google Maps place is matched to this facility")
    try:
        r = await _places_call("GET", f"places/{place_id}", params={"languageCode": "en", "regionCode": "SG"}, headers={"X-Goog-FieldMask": PLACE_FIELDS})
    except Exception as e:  # noqa: BLE001 - credentials or network
        log.exception("places call failed")
        raise HTTPException(status_code=502, detail=f"Google Maps could not be reached: {type(e).__name__}") from e
    if r.status_code != 200:
        log.warning("places call returned %s: %s", r.status_code, r.text[:300])
        raise HTTPException(status_code=502, detail=f"Google Maps returned HTTP {r.status_code}")
    place = r.json()
    return JSONResponse({
        "facility_id": facility_id,
        "name": (place.get("displayName") or {}).get("text"),
        "business_status": place.get("businessStatus"),
        "weekday_descriptions": (place.get("regularOpeningHours") or {}).get("weekdayDescriptions") or [],
        "maps_uri": place.get("googleMapsUri"),
        "attributions": [{"provider": a.get("provider"), "provider_uri": a.get("providerUri")} for a in place.get("attributions") or []],
        "source": "Google Maps",
    }, headers={"Cache-Control": "no-store"})


@app.on_event("startup")
async def places_self_check():
    """Log once whether this service's identity can call the Places API (an IDs-only search; no place content is read)."""
    if not PLACE_HOURS:
        return

    async def check():
        try:
            r = await _places_call("POST", "places:searchText", headers={"X-Goog-FieldMask": "places.id"},
                                   json={"textQuery": "Queenstown Polyclinic Singapore", "pageSize": 1, "regionCode": "SG"})
            log.info("places self-check: HTTP %s%s", r.status_code, "" if r.status_code == 200 else " " + r.text[:300])
        except Exception as e:  # noqa: BLE001
            log.warning("places self-check failed: %s: %s", type(e).__name__, str(e)[:300])

    asyncio.get_running_loop().create_task(check())


@app.api_route("/api/geo/{path:path}", methods=["GET", "POST"])
async def geo_proxy(path: str, request: Request):
    if not GEO_PATHS.match(path):
        raise HTTPException(status_code=404, detail="unknown Geo Analytics API path")
    body = None
    if request.method == "POST":
        try:
            body = await request.json()
        except ValueError as e:
            raise HTTPException(status_code=400, detail="request body must be JSON") from e
    try:
        r = await geo_client.request(request.method, path, json=body, params=dict(request.query_params))
    except Exception as e:  # noqa: BLE001 - upstream unreachable
        log.exception("geo api call failed")
        raise HTTPException(status_code=502, detail=f"Geo Analytics API unreachable: {type(e).__name__}") from e
    return Response(content=r.content, status_code=r.status_code, media_type=r.headers.get("content-type", "application/json"))


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=2000)
    session_id: str = Field(..., pattern=r"^[A-Za-z0-9_-]{8,64}$")


def _sse(payload):
    return f"data: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"


def _summarise(name, response):
    """One line for the chat transcript describing what a tool returned."""
    if "error" in response:
        return f"error: {str(response['error'])[:200]}"
    if name == "run_sql":
        return f"{response.get('row_count', 0)} rows, {response.get('bytes_processed', 0):,d} bytes scanned"
    if name == "walking_catchment":
        return f"{response.get('blocks_reached', 0)} blocks within {response.get('radius_m', 0):.0f} m"
    if name == "centre_mismatch":
        return f"{len(response.get('flows', []))} cross-boundary flows"
    if name == "facility_gap":
        if response.get("parameters", {}).get("open_at", "any") != "any":
            return f"{response.get('facilities_open', 0)} of {response.get('facilities_in_layer', 0)} facilities open (mock hours)"
        return f"{response.get('facilities_in_layer', 0)} facilities"
    if name == "transport_reliability":
        c = response.get("summary", {})
        return f"{c.get('routes', 0)} routes: {c.get('reliable', 0)} reliable, {c.get('at_risk', 0)} at risk, {c.get('unreliable', 0)} unreliable (mock travel times)"
    if name == "find_blocks":
        return f"{response.get('count', 0)} blocks found"
    if name == "list_data":
        return f"{len(response.get('tables', []))} tables"
    return "done"


@app.post("/api/chat")
async def chat(req: ChatRequest, request: Request):
    user = _user(request)

    async def stream():
        usage = {}
        streamed_text = False   # text already sent as partial chunks for the current model turn
        try:
            session = await sessions.get_session(app_name=APP_NAME, user_id=user, session_id=req.session_id)
            if session is None:
                session = await sessions.create_session(app_name=APP_NAME, user_id=user, session_id=req.session_id)
            message = types.Content(role="user", parts=[types.Part(text=req.message)])
            async for event in runner.run_async(user_id=user, session_id=session.id, new_message=message,
                                                run_config=RunConfig(streaming_mode=StreamingMode.SSE, max_llm_calls=12)):
                if event.error_code or event.error_message:
                    yield _sse({"type": "error", "message": f"model error {event.error_code or ''}: {event.error_message or ''}".strip()})
                    continue
                if event.usage_metadata and event.usage_metadata.total_token_count:
                    usage = {"total_tokens": event.usage_metadata.total_token_count}
                for part in (event.content.parts if event.content and event.content.parts else []):
                    if part.function_response:
                        response = dict(part.function_response.response or {})
                        ui = agent.take_ui(response.get("ui_ref")) if response.get("ui_ref") else None
                        yield _sse({"type": "tool_result", "name": part.function_response.name,
                                    "ok": "error" not in response, "summary": _summarise(part.function_response.name, response)})
                        if ui:
                            yield _sse({"type": "ui", **ui})
                    elif part.function_call:
                        if not event.partial:   # partial events can carry incomplete arguments
                            yield _sse({"type": "tool_call", "name": part.function_call.name, "args": dict(part.function_call.args or {})})
                    elif part.text and not part.thought:
                        if event.partial:
                            streamed_text = True
                            yield _sse({"type": "text", "text": part.text})
                        elif not streamed_text:   # the model answered without streaming
                            yield _sse({"type": "text", "text": part.text})
                if not event.partial:
                    streamed_text = False
        except Exception as e:  # noqa: BLE001 - report to the user instead of dropping the stream
            log.exception("chat failed")
            yield _sse({"type": "error", "message": f"{type(e).__name__}: {str(e)[:300]}"})
        yield _sse({"type": "done", "usage": usage})

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
