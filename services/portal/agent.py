"""The AGP assistant (internal name: geospace): an ADK agent on Gemini that answers questions with analysis recipes.

Order of preference, as in the target architecture:
  1. a verified recipe from the Geo Analytics API (deterministic, reproducible);
  2. read-only SQL over the public and derived tables, for questions no recipe covers.
The agent's identity cannot read igp_agency: resident figures reach it only as aggregates
returned by recipes.
"""
import asyncio
import datetime
import decimal
import os
import time
import uuid

from google.adk.agents import LlmAgent
from google.adk.models import Gemini
from google.cloud import bigquery
from google.genai import types

import geo_client

PROJECT = os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ["PROJECT_ID"]
BQ_LOCATION = os.environ.get("BQ_LOCATION", "asia-southeast1")
MODEL = os.environ.get("AGENT_MODEL", "gemini-3.5-flash")
# Regional endpoint: prompts and answers are processed in Singapore. Do not use "global" here.
MODEL_LOCATION = os.environ.get("AGENT_MODEL_LOCATION", "asia-southeast1")

SQL_MAX_BYTES = 200 * 1024 * 1024
SQL_MAX_ROWS = 100

INSTRUCTION = """
You are the assistant of the Agentic AI Geospatial Platform (AGP), a geospatial analysis assistant for social-service and community planners
working on Queenstown, Singapore. The people you help are not GIS specialists.

THE DATA (a demonstration data set)
- Seven sub-regions: the URA subzones COMMONWEALTH, DOVER, GHIM MOH, HOLLAND DRIVE,
  MARGARET DRIVE, MEI CHIN, TANGLIN HALT. Each has one assigned eldercare centre.
- 242 residential HDB blocks, public facility layers, and a walking network from OpenStreetMap.
- Block-level resident figures (age bands, women and men, and seniors living alone, as returned
  by the recipe tools) are SYNTHETIC: made up per block and fitted to Census 2020 totals.
  Fields ending in _female and _male are the split into women and men.
- The recipes also return a SYNTHETIC profile that rests on assumptions only (no real figure
  behind it). Of the seniors: seniors_mobility_limited (use a walking aid or wheelchair),
  seniors_dementia, seniors_low_income (on financial assistance), seniors_not_enrolled (not
  enrolled with any eldercare centre). Households: households_total, households_rental (in
  rental flats), households_with_children. These groups overlap; do not add them up.
- Sub-region totals in igp_core.census_age and igp_core.census_sex (by sex) are REAL Census 2020
  figures, not synthetic.
- MOCK data in igp_mock, standing in for Google Maps Platform sources the demo does not have:
  facility opening hours (igp_mock.facility_hours) and hourly road travel times on 14 routes from
  each assigned eldercare centre to Alexandra Hospital and National University Hospital
  (igp_mock.transport_routes, igp_mock.historical_travel_time). Mock data is made up; it is not real.
- Two of the seven centres are stand-in facilities.
- "Seniors" means residents aged 65 and over.

HOW TO WORK
1. Prefer the recipe tools. They are verified and reproducible:
   - walking_catchment: who lives within walking distance of a location.
   - centre_mismatch: seniors living alone who are closer to another sub-region's centre.
   - facility_gap: facilities of one type per sub-region, facilities per 1,000 seniors, and
     seniors living alone beyond walking distance of the nearest one. Set open_at to count only
     the facilities open on a weekday evening or at the weekend (mock opening hours). Set group
     to count another resident group instead, for example seniors with limited mobility.
   - transport_reliability: road travel time from each eldercare centre to the two hospitals in
     a time window such as the weekday morning peak, and how often a run is late (mock travel times).
2. To turn an address or block number into coordinates, call find_blocks first. It only knows
   residential HDB blocks. A facility can be looked up by name with run_sql on igp_core.facilities.
   Other places (MRT stations, malls, schools, landmarks) are not in the data: do not guess
   their coordinates; say so and ask for a nearby block address.
3. Use run_sql only when no recipe answers the question. Call list_data first to see tables and
   columns. SQL is read-only GoogleSQL over igp_core, igp_derived and igp_mock. Resident data is
   not readable by SQL; if the question needs resident numbers, use a recipe.
4. Never invent numbers. Every figure in your answer must come from a tool result in this
   conversation. If a tool returns null for a count, it was withheld because it is below the
   reporting threshold: say "fewer than 5", never guess the value.
5. If a tool reports an error, fix the request and try again, or explain what is not possible.
6. Real opening hours are not available to you. The user gets them by clicking the facility on
   the map: the pop-up shows them or links to the facility on Google Maps. If asked for a
   facility's real opening hours, say that and point to the map; never present the mock hours as
   real.
7. The map and the panels follow the latest recipe call. For every question about a place or a
   comparison of sub-regions, call the recipe again, even when an earlier result in this
   conversation already holds the figures.

HOW TO ANSWER
- Reply in the language the user wrote in.
- Lead with the answer in one or two sentences.
- The page draws charts under your answer from every recipe result, so the reader already sees
  the full breakdown there:
    walking_catchment: residents by age band, women and men, and the profile of the seniors;
    facility_gap: for each sub-region the number of facilities, the group beyond reach out of
      its total, and facilities per 1,000 seniors;
    centre_mismatch: for each sub-region the seniors living alone closer to another centre;
    transport_reliability: for each route the share of late runs and the typical minutes.
  Never write a table for a recipe result, and do not list every sub-region, route or age band.
  In two to four sentences, give the figures that answer the question and say what stands out.
- Use a table only for run_sql results, or when the user asks for one. Five columns at most,
  short headers, plain text in cells: no HTML tags such as <br>.
- Distances are walking distances in metres unless you say otherwise.
- When you report block-level resident figures from a recipe, add one short line saying they are
  synthetic demo data. When you report Census 2020 sub-region totals, say they are Census 2020
  figures; do not call them synthetic.
- When an answer uses opening hours or road travel times, add one short line saying they are
  mock data standing in for Google Maps Platform sources (place opening hours; Roads Management
  Insights), not real measurements.
- Write "seniors living alone" in full, in table headers too. Do not shorten it to "SLA": in this
  project SLA means the Singapore Land Authority.
- The map next to the chat shows recipe results automatically; do not describe how to draw them.
""".strip()

_bq_client = None
_ui_payloads = {}   # reference id -> (created, payload); read once by the chat stream


def _bq():
    global _bq_client
    if _bq_client is None:
        _bq_client = bigquery.Client(project=PROJECT, location=BQ_LOCATION, credentials=_dev_credentials())
    return _bq_client


def _dev_credentials():
    """Local development only; see services/geo_api/store.py."""
    token = os.environ.get("GOOGLE_OAUTH_ACCESS_TOKEN")
    if not token:
        return None
    from google.oauth2.credentials import Credentials
    return Credentials(token=token)


def _stash_ui(kind, payload):
    """Keep the full result for the map; the model only sees a compact summary plus this id."""
    now = time.time()
    for key in [k for k, (t, _) in _ui_payloads.items() if now - t > 600]:
        _ui_payloads.pop(key, None)
    ref = uuid.uuid4().hex
    _ui_payloads[ref] = (now, {"kind": kind, "payload": payload})
    return ref


def take_ui(ref):
    item = _ui_payloads.pop(ref, None)
    return item[1] if item else None


# ------------------------------------------------------------------------------- tools
async def list_data() -> dict:
    """Lists the tables available for SQL with their columns, the facility layers, and notes on data quality.

    Call this before writing SQL.
    """
    ok, meta = await geo_client.call("GET", "v1/meta")
    if not ok:
        return meta

    def columns():
        sql = """
            SELECT table_schema || '.' || table_name AS table_name, STRING_AGG(column_name || ' ' || data_type, ', ' ORDER BY ordinal_position) AS columns
            FROM (SELECT * FROM igp_core.INFORMATION_SCHEMA.COLUMNS UNION ALL SELECT * FROM igp_derived.INFORMATION_SCHEMA.COLUMNS
                  UNION ALL SELECT * FROM igp_mock.INFORMATION_SCHEMA.COLUMNS)
            GROUP BY 1"""
        return {r["table_name"]: r["columns"] for r in _bq().query(sql).result()}

    try:
        cols = await asyncio.to_thread(columns)
    except Exception as e:  # noqa: BLE001 - reported to the model
        return {"error": f"could not read table columns: {type(e).__name__}: {str(e)[:300]}"}
    tables = [{"table": c["table_name"], "title": c["title"], "kind": c["kind"], "description": c["description"],
               "source": c["source"], "readable_by_sql": c["agent_readable"], "columns": cols.get(c["table_name"])}
              for c in meta["catalog"]]
    return {"tables": tables, "facility_layers": meta["facility_layers"], "notes": meta["notes"],
            "facility_gap_open_at": meta.get("open_at_options"), "transport_periods": meta.get("transport_periods"),
            "sql_dialect": "GoogleSQL (BigQuery). GEOGRAPHY columns support ST_ functions such as ST_DISTANCE and ST_DWITHIN."}


async def find_blocks(query: str) -> dict:
    """Finds residential HDB blocks by address text or postal code and returns their coordinates.

    Args:
        query: Part of an address, for example "107 C'WEALTH CRES" or "BLK 18 GHIM MOH", or a 6-digit postal code.
            Street names use HDB abbreviations: C'WEALTH, RD, AVE, DR, CRES, CL, ST.
    """
    ok, body = await geo_client.call("GET", "v1/blocks/search", params={"q": query, "limit": 10})
    return body


async def walking_catchment(lon: float, lat: float, radius_m: float = 300, name: str = "") -> dict:
    """Counts the residents who live within a walking distance of a location: by age band, women and men, and seniors living alone.

    Args:
        lon: Longitude of the location (WGS84).
        lat: Latitude of the location (WGS84).
        radius_m: Walking distance in metres, 50 to 1500. Default 300.
        name: A short label for the location, shown on the map.
    """
    ok, body = await geo_client.call("POST", "v1/recipes/walking_catchment",
                                     json={"sites": [{"id": "Q1", "name": name or None, "lon": lon, "lat": lat}], "radius_m": radius_m})
    if not ok:
        return body
    site = body["sites"][0]
    return {
        "radius_m": site["radius_m"],
        "blocks_reached": site["block_count"],
        "dwelling_units": site["dwelling_units"],
        "blocks_by_subregion": site["blocks_by_subregion"],
        "nearest_blocks": site["blocks"][:8],
        "residents": site["population"],
        "withheld_counts": site["suppressed"],
        "off_network": site["off_network"],
        "notes": body["notes"],
        "ui_ref": _stash_ui("catchment", body),
    }


async def centre_mismatch(min_gain_m: float = 0) -> dict:
    """Finds seniors living alone who are closer on foot to another sub-region's eldercare centre than to their own.

    Args:
        min_gain_m: Only count a block when the other centre is closer by at least this many metres. Default 0.
    """
    ok, body = await geo_client.call("POST", "v1/recipes/centre_mismatch", json={"min_gain_m": min_gain_m})
    if not ok:
        return body
    return {
        "parameters": body["parameters"],
        "by_subregion": body["subregions"],
        "flows": [c for c in body["cells"] if c["home_subregion"] != c["served_best_by"]],
        "notes": body["notes"],
        "ui_ref": _stash_ui("mismatch", body),
    }


async def facility_gap(layer: str, radius_m: float = 400, open_at: str = "any", group: str = "seniors_living_alone") -> dict:
    """Compares sub-regions on one type of facility.

    Returns, per sub-region: the number of facilities, facilities per 1,000 residents aged 65 and over
    (Census 2020), and the seniors living alone (in total, women, men) who live beyond a walking distance
    of the nearest facility. Use this for questions such as "which sub-region has the fewest clinics per
    senior" or "which sub-regions have no eldercare service open on weekday evenings".

    Args:
        layer: One of eldercare, clinic, family_service, social_service_agency, community_club, community_garden.
        radius_m: Walking distance in metres, 50 to 3000. Default 400.
        open_at: Count only the facilities open at this time, using MOCK opening hours. One of: any (default,
            opening hours ignored), weekday_day (a weekday at 10:30), weekday_evening (a weekday at 19:30),
            saturday_morning (Saturday at 10:30), sunday_morning (Sunday at 10:30).
        group: The resident group to count beyond reach (synthetic figures). One of: seniors_living_alone (default),
            seniors_65_plus, seniors_mobility_limited, seniors_dementia, seniors_low_income (on financial assistance),
            seniors_not_enrolled (not enrolled with any eldercare centre), households_with_children, households_rental.
            The result has group_total, group_beyond and group_share_beyond per sub-region.
    """
    group = group or "seniors_living_alone"
    ok, body = await geo_client.call("POST", "v1/recipes/facility_gap",
                                     json={"layer": layer, "radius_m": radius_m, "open_at": open_at or "any", "group": group})
    if not ok:
        return body
    rows = body["subregions"]
    if group != "seniors_living_alone":   # one set of resident figures per answer: the model does not see the default group's columns
        rows = [{k: v for k, v in row.items() if not k.startswith("seniors_living_alone") and k != "share_beyond"} for row in rows]
    return {
        "parameters": body["parameters"],
        "facilities_in_layer": body["facility_count_all_hours"],
        "facilities_open": body["facility_count"],
        "opening_hours_are_mock": body["opening_hours_are_mock"],
        "by_subregion": rows,
        "notes": body["notes"],
        "ui_ref": _stash_ui("facility_gap", body),
    }


async def transport_reliability(period: str = "weekday_am_peak", slack_min: float = 5) -> dict:
    """Reports road travel time from each sub-region's eldercare centre to Alexandra Hospital and National University Hospital in one time window.

    Per route: distance, free-flow minutes, typical minutes (median), bad-day minutes (90th percentile), the share
    of runs that are late, and a status (reliable, at_risk, unreliable). Travel times are MOCK data standing in for
    Roads Management Insights. Use this for questions about how reliable eldercare transport is at peak hours.

    Args:
        period: One of weekday_am_peak (07:00 to 09:00), weekday_midday (11:00 to 14:00), weekday_pm_peak (17:00 to 19:00),
            weekday_evening (20:00 to 22:00), weekend_day (10:00 to 18:00).
        slack_min: Minutes over the free-flow time that still count as on time. Default 5.
    """
    ok, body = await geo_client.call("POST", "v1/recipes/transport_reliability", json={"period": period, "slack_min": slack_min})
    if not ok:
        return body
    return {
        "parameters": body["parameters"],
        "summary": body["summary"],
        "routes": [{k: v for k, v in r.items() if k != "geometry"} for r in body["routes"]],
        "travel_times_are_mock": True,
        "notes": body["notes"],
        "ui_ref": _stash_ui("transport", body),
    }


def _json_safe(value):
    if isinstance(value, (datetime.date, datetime.datetime, datetime.time)):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, bytes):
        return f"<{len(value)} bytes>"
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, str) and len(value) > 300:
        return value[:300] + "..."
    return value


def _run_sql(sql):
    sql = sql.strip().rstrip(";").strip()
    try:
        dry = _bq().query(sql, job_config=bigquery.QueryJobConfig(dry_run=True, use_query_cache=False))
    except Exception as e:  # noqa: BLE001 - syntax and permission errors go back to the model
        message = str(e)
        hint = " Resident data is only available through the recipe tools." if "igp_agency" in sql else ""
        return {"error": message[:600] + hint}
    if dry.statement_type != "SELECT":
        return {"error": f"only a single SELECT statement is allowed (this is {dry.statement_type})"}
    if dry.total_bytes_processed > SQL_MAX_BYTES:
        return {"error": f"query would scan {dry.total_bytes_processed:,d} bytes; the limit is {SQL_MAX_BYTES:,d}"}
    try:
        job = _bq().query(sql, job_config=bigquery.QueryJobConfig(maximum_bytes_billed=SQL_MAX_BYTES))
        result = job.result(max_results=SQL_MAX_ROWS + 1)
        rows = [dict(r) for r in result]
        # Column names come from the result, not job.schema: job.schema is only set for dry runs,
        # so it is None here and a query that matches no rows used to crash the tool.
        columns = [f.name for f in (result.schema or [])]
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)[:600]}
    truncated = len(rows) > SQL_MAX_ROWS
    rows = [_json_safe(r) for r in rows[:SQL_MAX_ROWS]]
    out = {"sql": sql, "columns": columns, "rows": rows, "row_count": len(rows), "truncated": truncated,
           "bytes_processed": job.total_bytes_processed}
    if not rows:
        out["note"] = "The query ran and matched no rows."
    return out


async def run_sql(sql: str) -> dict:
    """Runs one read-only GoogleSQL SELECT over the igp_core, igp_derived and igp_mock tables and returns up to 100 rows.

    Use only when no recipe tool answers the question. Resident data (igp_agency) is not readable.

    Args:
        sql: A single SELECT statement. Refer to tables as igp_core.blocks, igp_derived.walk_matrix and so on.
    """
    try:
        result = await asyncio.to_thread(_run_sql, sql)
    except Exception as e:  # noqa: BLE001 - a tool must report to the model, never end the chat turn
        return {"error": f"the query could not be run: {type(e).__name__}: {str(e)[:300]}"}
    if "error" not in result:
        result["ui_ref"] = _stash_ui("sql", dict(result))
    return result


def build_agent():
    return LlmAgent(
        name="geospace",
        description="Answers planning questions about Queenstown with verified geospatial recipes.",
        model=Gemini(model=MODEL, client_kwargs={"enterprise": True, "project": PROJECT, "location": MODEL_LOCATION,
                                               "credentials": _dev_credentials()}),
        instruction=INSTRUCTION,
        tools=[list_data, find_blocks, walking_catchment, centre_mismatch, facility_gap, transport_reliability, run_sql],
        generate_content_config=types.GenerateContentConfig(temperature=0.2),
    )
